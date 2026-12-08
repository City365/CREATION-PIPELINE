"""Project asset appearances projected from saved production documents."""

import json
import re
from pathlib import Path

PICTURE = re.compile(r'<Picture\s+(\d+)>', re.I)
QUALIFIER = re.compile(r'[（(][^）)]*[）)]')
FIELDS = ('角色', '物品', '场景', '人物锚点', '场景锚点', '剧情承接')
SCRIPT_SCENE = re.compile(r'^\s*(?:#+\s*)?(?:【场景\s*|EP\d+-SC)(\d+)(?:】\s*|[ \t]+)([^\r\n]+)', re.M)
FIELD_LINE = re.compile(r'^[ 	]*(' + '|'.join(FIELDS) + r')[：:][ 	]*([^\r\n]+)', re.M)


def decode(text):
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def entities(line):
    for part in re.split(r'[、，,；;](?![^（(]*[）)])', line):
        description = PICTURE.sub('', part).strip()
        name = QUALIFIER.sub('', description).strip()
        if name and name not in ('无', '无道具', '无角色', '暂无'):
            yield name, {int(index) for index in PICTURE.findall(part)}, description if description != name else ''


def script_groups(script):
    headings = list(SCRIPT_SCENE.finditer(script))
    for index, match in enumerate(headings):
        section = script[match.end() : headings[index + 1].start() if index + 1 < len(headings) else None]
        roles = re.search(r'^\s*【人物】[ 	]*([^\r\n]+)', section, re.M)
        props = re.search(r'^\s*【(?:道具|物品)】[ 	]*([^\r\n]+)', section, re.M)
        state = re.search(r'^\s*【状态】[ 	]*([^\r\n]+)', section, re.M)
        scene = re.sub(r'^(内外|外内|内|外)\s*[·・]\s*(.*?)\s*[·・]\s*(.+)$', r'\2｜\1｜\3', match[2])
        yield {
            'id': f'场景 {int(match[1])}',
            'scene': scene,
            'details': state[1] if state else '',
            'headers': {'角色': roles[1] if roles else '', '物品': props[1] if props else ''},
        }


def asset_links(db, task_id, project_root, documents, load_documents=None):
    episodes = []
    assets = {}
    checked_paths = {}
    root = (project_root / 'assets').resolve()

    def reference(image):
        path = image.get('path', '').replace(chr(92), '/')
        if path not in checked_paths:
            source = Path(path)
            if not source.is_absolute():
                source = root / path.removeprefix('assets/')
            try:
                target = source.resolve()
                relative = target.relative_to(root)
                checked_paths[path] = (
                    relative.as_posix()
                    if relative.parts
                    and relative.parts[0] == '素材'
                    and target.is_file()
                    and root.is_relative_to(project_root)
                    else ''
                )
            except (ValueError, OSError, RuntimeError):
                checked_paths[path] = ''
        return checked_paths[path]

    for row in db.execute(
        """
        SELECT e.episode_id, e.title, d.name, d.content
        FROM production_episodes e LEFT JOIN production_documents d
          ON d.task_id=e.task_id AND d.episode_id=e.episode_id
          AND d.name IN (?, ?, ?, ?)
        WHERE e.task_id=? ORDER BY CAST(substr(e.episode_id,3) AS INTEGER)
        """,
        (*documents.values(), task_id),
    ):
        if not episodes or episodes[-1]['id'] != row['episode_id']:
            episodes.append({'id': row['episode_id'], 'title': row['title'], 'docs': {}})
        if row['name']:
            episodes[-1]['docs'][row['name']] = row['content']

    for ep in episodes:
        docs = ep.pop('docs')
        if load_documents:
            docs = load_documents(ep['id'])
        number = int(ep['id'][2:])
        board = decode(docs.get(documents['board'])).get('groups') or []
        prompt_text = docs.get(documents['prompts'], '')
        prompts = {row['id']: row['prompt'] for row in decode(prompt_text).get('groups', [])}
        if not prompts and board:
            blocks = re.findall(r'_::~OUTPUT_START::~_(.*?)_::~OUTPUT_END::~_', prompt_text, re.S)
            if len(blocks) == len(board):
                prompts = {group['id']: block for group, block in zip(board, blocks)}
        batch = decode(docs.get(documents['json'])).get('items') or []
        # Skill 6 preserves storyboard group order. Verify the count before linking positions.
        aligned = bool(board) and len(batch) == len(board)
        groups = board or list(script_groups(docs.get(documents['script'], '')))
        ep['indexed'] = bool(groups)
        for index, group in enumerate(groups):
            group_id = group['id']
            item = batch[index] if aligned else {}
            prompt = item.get('prompt') or prompts.get(group_id, '')
            fields = group.get('headers') or dict(FIELD_LINE.findall(prompt))
            scene = group.get('scene', '')
            scene_name = re.split(r'[|｜]', scene, 1)[0].strip()
            images = {}
            for slot, image in enumerate(item.get('images', []), 1):
                if rel := reference(image):
                    images[slot] = (rel, PICTURE.sub('', image.get('note', '')).strip())

            scene_slots = {int(slot) for slot in PICTURE.findall(fields.get('场景', ''))}
            entries = [('场景', scene_name, scene_slots, '')]
            for field, kind in [('角色', '角色'), ('物品', '道具')]:
                entries.extend((kind, *entity) for entity in entities(fields.get(field, '')))
            for kind, name, slots, description in entries:
                if not name:
                    continue
                key = f'{kind}:{name}'
                asset = assets.setdefault(key, {'id': key, 'name': name, 'type': kind, 'states': []})
                if asset['states'] and (asset['states'][-1]['ep'], asset['states'][-1]['at']) == (number, group_id):
                    continue
                refs = []
                for slot, (rel, note) in images.items():
                    filename = rel.rsplit('/', 1)[-1]
                    if slot in slots or name in note or name in filename:
                        refs.append({'path': rel, 'name': filename, 'note': note})
                context = fields.get('场景锚点' if kind == '场景' else '人物锚点') or group.get('details', '')
                look = description or '；'.join(dict.fromkeys(ref['name'].rsplit('.', 1)[0] for ref in refs))
                if not look:
                    look = next((part.strip() for part in re.split(r'[；。]', context) if name in part), '')
                asset['states'].append(
                    {
                        'ep': number,
                        'episodeTitle': ep['title'],
                        'at': group_id,
                        'order': index,
                        'scene': scene,
                        'look': look,
                        'event': group.get('continuity') or fields.get('剧情承接', ''),
                        'carry': context,
                        'refs': refs,
                    }
                )
    return {'episodes': episodes, 'assets': list(assets.values())}
