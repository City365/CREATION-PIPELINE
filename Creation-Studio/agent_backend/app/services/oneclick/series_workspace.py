"""Standard subproject paths and reproducible per-episode review workbooks."""

import argparse
import csv
import json
import os
import re
import unicodedata
import uuid
from io import BytesIO, StringIO
from pathlib import Path

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.persistence import workspace_catalog as catalog
from app.services.workspace.project_files import atomic

TABLES = {
    '资产总表': ('asset_id', 'name', 'type', 'description', 'status', 'adopted_version_id'),
    '出镜与使用': ('asset_id', 'episode', 'shot', 'usage', 'version_id'),
    '资产提示词': ('prompt_id', 'asset_id', 'usage', 'prompt', 'version'),
    '文件与版本': ('version_id', 'asset_id', 'file_id', 'relative_path', 'task_id', 'prompt_id'),
}
ASSET_DETAILS = ('appearance', 'priority', 'source', 'keywords')
TABLE_LABELS = {
    '资产总表': (
        '资产编号',
        '名称',
        '类型',
        '设定与变体',
        '采用状态',
        '采用版本',
        '原始出镜说明',
        '优先级',
        '来源',
        '英文关键词',
    ),
    '出镜与使用': ('资产编号', '集号', '镜号', '出镜与用途', '版本'),
    '资产提示词': ('提示词编号', '资产编号', '用途', '提示词正文', '版本'),
    '文件与版本': ('版本编号', '资产编号', '文件编号', '工作区相对路径', '来源任务', '提示词编号'),
}
MEDIA = {'角色', '场景', '道具', '参考素材', '图片', '视频', '配音', '成片'}
EPISODE = re.compile(r'EP[0-9]{3,}')
SHOT = re.compile(r'SH[0-9]{3,}')
ASSET_COLORS = {
    '人物': '245A81',
    '场景': '267260',
    '道具': '89602B',
    '声音': '5F527C',
    '主题风格': '863F6E',
    '画布布局': '306A75',
}
VISUAL_ASSET_COLUMNS = (
    '编号',
    '名称',
    '出现位置',
    '变化或样式',
    '时间',
    '主题风格',
    '画布布局',
    '画面描述',
    '生成提示词',
    '优先级',
    '来源',
    '英文关键词',
)


class Series:
    def __init__(self, root, project, folder):
        self.root = Path(root).resolve(strict=True)
        self.project = project
        if not folder or '/' in folder or chr(92) in folder:
            raise ValueError('子项目目录必须是一个名称')
        self.text = f'project/{folder}'
        self.media = f'assets/{folder}'
        self.path(self.text)
        self.path(self.media)
        with catalog.connection(project, self.root) as db:
            if db is None:
                raise ValueError('父项目文件索引尚未初始化')

    def path(self, relative):
        return catalog.address(self.root, relative)

    def init(self, source=None):
        manifest = self.text + '/子项目.json'
        existing = self.path(manifest)
        if existing.is_file():
            if not catalog.lookup(self.project, self.root, relative=manifest):
                raise ValueError('既有目录缺少有效子项目登记')
        else:
            if self.path(self.text).exists() or self.path(self.media).exists():
                raise ValueError('已有同名目录，请先核对历史文件')
            self.write(manifest, json.dumps({'id': str(uuid.uuid4()), 'template': 1}, ensure_ascii=False))
        for name in ('小说/分集', '剧本/分集', '分镜', '视频提示词', '资产关联', '任务', '汇总'):
            self.path(f'{self.text}/{name}').mkdir(parents=True, exist_ok=True)
        for name in ('角色', '场景', '道具', '参考素材', '镜头产物', '配音', '成片'):
            self.path(f'{self.media}/{name}').mkdir(parents=True, exist_ok=True)
        for name, fields in TABLES.items():
            relative = f'{self.text}/资产关联/{name}.csv'
            if not self.path(relative).exists():
                self.write(relative, ','.join(fields + (ASSET_DETAILS if name == '资产总表' else ())) + '\n')
        for kind in ('小说', '剧本'):
            relative = self.document(kind)
            if kind == '小说' and source is not None:
                self.write(relative, source)
            elif not self.path(relative).exists():
                self.write(relative, '')
        self.refresh()
        return json.loads(existing.read_text(encoding='utf-8'))

    def episode(self, episode, shot=None):
        if not EPISODE.fullmatch(episode) or (shot is not None and not SHOT.fullmatch(shot)):
            raise ValueError('集号或镜号无效')
        for name in ('分镜', '视频提示词', '任务'):
            self.path(f'{self.text}/{name}/{episode}').mkdir(parents=True, exist_ok=True)
        for name in ('配音', '成片'):
            self.path(f'{self.media}/{name}/{episode}').mkdir(parents=True, exist_ok=True)
        for name in ('图片', '视频') if shot else ():
            self.path(f'{self.media}/镜头产物/{episode}/{shot}/{name}').mkdir(parents=True, exist_ok=True)

    def document(self, kind, episode=None, shot=None):
        if episode and not EPISODE.fullmatch(episode):
            raise ValueError('集号无效')
        if kind in ('小说', '剧本'):
            name = '总文本' if kind == '小说' else '总剧本'
            suffix = f'分集/{episode}' if episode else name
            return f'{self.text}/{kind}/{suffix}.md'
        if kind in ('分镜', '视频提示词') and episode and shot and SHOT.fullmatch(shot):
            return f'{self.text}/{kind}/{episode}/{shot}.md'
        if kind == '任务' and episode:
            return f'{self.text}/任务/{episode}/生成任务.json'
        if kind in TABLES and not episode:
            return f'{self.text}/资产关联/{kind}.csv'
        raise ValueError('文件类型、集号和镜号组合无效')

    def write(self, relative, content):
        return catalog.write_document(self.project, self.root, relative, content, actor='series')

    def save(self, kind, content, episode=None, shot=None):
        self.require_initialized()
        relative = self.document(kind, episode, shot)
        if kind == '任务':
            batch = json.loads(content)
            if not isinstance(batch, dict) or batch.get('version') != 1 or not batch.get('items'):
                raise ValueError('需要版本 1 的非空任务包')
            if batch.get('baseDir'):
                raise ValueError('任务引用以父工作区为基准')
            batch['pathScope'] = 'workspace'
            for task in batch['items']:
                if not isinstance(task, dict):
                    raise ValueError('任务条目必须是对象')
                if task.get('shot') and not SHOT.fullmatch(str(task['shot'])):
                    raise ValueError('任务镜号无效')
                duration = task.get('duration', batch.get('defaults', {}).get('duration', 10))
                if type(duration) is not int or not 1 <= duration <= 15:
                    raise ValueError('任务时长必须为 1–15 整数秒')
                if not all(isinstance(task.get(key), str) and task[key].strip() for key in ('title', 'prompt')):
                    raise ValueError('任务必须包含标题和提示词')
                for item in [*task.get('images', []), *task.get('audios', [])]:
                    if not self.path(item['path']).is_file():
                        raise ValueError(f'参考文件缺失 {item["path"]}')
            content = json.dumps(batch, ensure_ascii=False, indent=2) + chr(10)
        if kind in TABLES:
            reader = csv.DictReader(StringIO(content.lstrip('\ufeff')))
            fields = TABLES[kind]
            accepted = [list(fields)]
            if kind == '资产总表':
                accepted.append(list(fields + ASSET_DETAILS))
            if reader.fieldnames not in accepted or any(None in row or None in row.values() for row in reader):
                raise ValueError('资产关联表列不符合标准')
            content = content.lstrip('\ufeff')
        if episode:
            self.episode(episode, shot)
        return self.write(relative, content)

    def require_initialized(self):
        relative = f'{self.text}/子项目.json'
        if not self.path(relative).is_file() or not catalog.lookup(self.project, self.root, relative=relative):
            raise ValueError('请先初始化子项目')

    def asset(self, kind, source, episode=None, shot=None):
        self.require_initialized()
        if kind not in MEDIA:
            raise ValueError('素材类型无效')
        source = Path(source)
        if kind in ('图片', '视频'):
            if not episode or not shot:
                raise ValueError('镜头产物需要集号和镜号')
            self.episode(episode, shot)
            folder = f'镜头产物/{episode}/{shot}/{kind}'
        elif kind in ('配音', '成片'):
            if not episode:
                raise ValueError('配音和成片需要集号')
            self.episode(episode)
            folder = f'{kind}/{episode}'
        else:
            folder = kind
        relative = f'{self.media}/{folder}/{source.name}'
        target = self.path(relative)
        data = source.read_bytes()
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open('xb') as stream:
                stream.write(data)
        except FileExistsError:
            if target.read_bytes() != data:
                raise ValueError('素材重名，请使用新的版本文件名')
        return catalog.register(self.project, self.root, relative, data)

    def read(self, relative):
        file = self.path(relative)
        return file.read_text(encoding='utf-8-sig') if file.is_file() else ''

    def refresh(self, episode=None):
        self.require_initialized()
        if episode and not EPISODE.fullmatch(episode):
            raise ValueError('集号无效')
        episodes = sorted(
            p.name
            for p in self.path(f'{self.text}/分镜').iterdir()
            if EPISODE.fullmatch(p.name) and not p.is_symlink() and p.is_dir()
        )
        if episode and episode not in episodes:
            raise ValueError('该集尚未初始化')
        output = f'{self.text}/汇总'
        workbooks = []
        overview = Workbook()
        sheet = overview.active
        sheet.title = '项目总览'
        stages = ('小说', '剧本', '分镜', '视频提示词', '任务', '成片')
        sheet.append(['全剧资料', '总小说', '总剧本'])
        for kind, title in (('小说', '总小说'), ('剧本', '总剧本')):
            full = overview.create_sheet(title)
            full.append(['文档', '完整正文'])
            append_text(full, title, self.read(self.document(kind)))
        sheet.append(['集号', *stages, '单集汇总'])
        tables = self.asset_tables()
        for eid in episodes:
            docs = [
                self.document('小说', eid),
                self.document('剧本', eid),
                f'{self.text}/分镜/{eid}/分镜合集.md',
                f'{self.text}/视频提示词/{eid}/视频提示词合集.md',
                self.document('任务', eid),
                f'{self.media}/成片/{eid}',
            ]
            if episode is None or eid == episode:
                book = self.episode_book(eid, docs, tables)
                workbooks.append((f'{output}/{eid}.xlsx', book))
            sheet.append(
                [
                    eid,
                    *('已收录' if self.read(p).strip() else '待补' for p in docs[:-1]),
                    file_names(self, docs[-1]),
                    f'{eid}.xlsx',
                ]
            )
        workbooks.append((f'{output}/项目总览.xlsx', overview))
        asset_path = f'{self.text}/资产关联/资产关联.xlsx'
        existing_asset_book = self.path(asset_path)
        curated = existing_asset_book.is_file() and self.has_curated_asset_book(existing_asset_book)
        if not curated:
            workbooks.append((asset_path, self.asset_book(tables)))
        for relative, book in workbooks:
            save_book(self, relative, book)

    def asset_tables(self):
        return {name: list(csv.DictReader(StringIO(self.read(self.document(name))))) for name in TABLES}

    @staticmethod
    def has_curated_asset_book(path):
        with path.open('rb') as stream:
            book = load_workbook(stream, read_only=True)
            try:
                return {'人物出图', '道具出图', '场景出图', '风格与版式'}.issubset(book.sheetnames)
            finally:
                book.close()

    def adopt_asset_book(self, source):
        self.require_initialized()
        if not self.has_curated_asset_book(source):
            raise ValueError('出图工作簿缺少人物、道具、场景或风格与版式页签')
        book = load_workbook(source)
        tables = self.asset_tables()
        for name in ('声音', '出镜与使用', '文件与版本'):
            if name in book.sheetnames:
                raise ValueError(f'参考工作簿已有 {name} 页签，请先核对')
            key = '资产总表' if name == '声音' else name
            rows = tables[key]
            if name == '声音':
                rows = [row for row in rows if row['type'] == '声音']
            if not rows:
                continue
            sheet = book.create_sheet(name)
            fields = TABLES[key] + (ASSET_DETAILS if name == '声音' else ())
            sheet.append(TABLE_LABELS[key])
            for row in rows:
                sheet.append([row.get(field) for field in fields])
            sheet.freeze_panes = 'B2'
            sheet.auto_filter.ref = sheet.dimensions
            sheet.sheet_properties.tabColor = '5F527C'
            for cell in sheet[1]:
                cell.fill = PatternFill('solid', fgColor='5F527C')
                cell.font = Font(color='FFFFFF', bold=True)
            for col in sheet.columns:
                sheet.column_dimensions[col[0].column_letter].width = 24
                for cell in col:
                    cell.alignment = Alignment(wrap_text=True, vertical='top')
                    if isinstance(cell.value, str) and cell.row > 1:
                        cell.data_type = 's'
        buffer = BytesIO()
        book.save(buffer)
        atomic(self.path(f'{self.text}/资产关联/资产关联.xlsx'), buffer.getvalue())

    def asset_book(self, tables):
        book = Workbook()
        book.remove(book.active)
        raw_config = self.read(f'{self.text}/资产关联/提示词配置.json')
        config = json.loads(raw_config) if raw_config else {}
        theme = config.get('theme', {})
        layout = config.get('layout', {})
        overrides = config.get('assets', {})
        groups = {}
        for row in tables['资产总表']:
            groups.setdefault(row['type'], []).append(row)

        for name in ('人物', '场景', '道具'):
            sheet = book.create_sheet(name)
            sheet.append(VISUAL_ASSET_COLUMNS)
            for row in groups.pop(name, []):
                detail = overrides.get(row['asset_id'], {})
                style = detail.get('style', '')
                time = detail.get('time', '')
                appearance = row.get('appearance')
                description = detail.get('description') or '，'.join(filter(None, (row['name'], row['description'])))
                components = (
                    ('主题风格', theme.get('description')),
                    ('画布布局', layout.get('description')),
                    ('时间', time),
                    ('变化或样式', style),
                    ('画面描述', description),
                )
                prompt = chr(10).join(f'{field}：{value}' for field, value in components if value)
                sheet.append(
                    [
                        row['asset_id'],
                        row['name'],
                        appearance,
                        style,
                        time,
                        theme.get('name'),
                        layout.get('name'),
                        description,
                        prompt,
                        row.get('priority'),
                        row.get('source'),
                        row.get('keywords'),
                    ]
                )
        for title, preset in (('主题风格', theme), ('画布布局', layout)):
            sheet = book.create_sheet(title)
            sheet.append(['名称', '用于生成提示词的正文', '来源'])
            if preset:
                sheet.append([preset.get('name'), preset.get('description'), preset.get('source')])
        for name, rows in groups.items():
            title = '声音' if name == '声音' else '其他资产'
            if title not in book.sheetnames:
                book.create_sheet(title).append(TABLE_LABELS['资产总表'])
            for row in rows:
                book[title].append([row.get(field) for field in TABLES['资产总表'] + ASSET_DETAILS])
        for name in ('出镜与使用', '资产提示词', '文件与版本'):
            if tables[name]:
                sheet = book.create_sheet(name)
                sheet.append(TABLE_LABELS[name])
                for row in tables[name]:
                    sheet.append([row.get(field) for field in TABLES[name]])
        return book

    def episode_book(self, episode, docs, tables):
        book = Workbook()
        overview = book.active
        overview.title = '本集总览'
        overview.append(['集号', '小说分集', '分集剧本', '分镜组', '提示词组', '生成任务', '资产记录', '成片'])
        full = book.create_sheet('本集完整稿')
        full.append(['文档', '完整正文'])
        shot_sheet = book.create_sheet('逐镜对照')
        shot_sheet.append(['组号', '分镜原文', '视频提示词原文', '已关联资产', '任务', '镜头产物'])
        asset_sheet = book.create_sheet('本集资产')
        asset_sheet.append(
            [
                '资产编号',
                '名称',
                '类型',
                '设定与变体',
                '本集位置',
                '出镜或用途',
                '优先级',
                '来源',
                '英文关键词',
                '采用版本',
                '实体文件',
            ]
        )
        shots = {}
        for kind in ('分镜', '视频提示词'):
            prefix = f'{self.text}/{kind}/{episode}'
            parts = []
            for file in sorted(self.path(prefix).glob('SH*.md')):
                if SHOT.fullmatch(file.stem):
                    text = self.read(f'{prefix}/{file.name}')
                    shots.setdefault(file.stem, {})[kind] = text
                    if text.strip():
                        parts.append(f'## {file.stem}' + chr(10) * 2 + text.strip())
            if parts or self.path(f'{prefix}/{kind}合集.md').exists():
                self.write(f'{prefix}/{kind}合集.md', (chr(10) * 2).join(parts))

        batch = self.read(self.document('任务', episode))
        tasks = json.loads(batch).get('items', []) if batch else []
        for title, relative in zip(('小说分集', '分集剧本', '分镜合集', '视频提示词合集', '生成任务 JSON'), docs):
            append_text(full, title, self.read(relative))
        by_shot = {}
        for task in tasks:
            if task.get('shot'):
                by_shot.setdefault(task['shot'], []).append(task['title'])

        assets = {row['asset_id']: row for row in tables['资产总表']}
        versions = {row['version_id']: row for row in tables['文件与版本']}
        uses = {}
        asset_count = 0
        for row in tables['出镜与使用']:
            if row['episode'] != episode:
                continue
            aid = row['asset_id']
            asset = assets.get(aid, {})
            version_id = row['version_id'] or asset.get('adopted_version_id')
            version = versions.get(version_id, {})
            file = (
                catalog.lookup(self.project, self.root, file_id=version['file_id']) if version.get('file_id') else None
            )
            relative = file['relative_path'] if file else version.get('relative_path')
            status = '待关联实体文件'
            if (version.get('file_id') and not file) or (version_id and not version):
                status = '引用失效'
            elif relative:
                status = relative if self.path(relative).is_file() else '文件缺失'
            shot = row['shot']
            if SHOT.fullmatch(shot):
                uses.setdefault(shot, []).append(asset.get('name', aid))
            asset_sheet.append(
                [
                    aid,
                    asset.get('name', '关联失效'),
                    asset.get('type'),
                    asset.get('description'),
                    shot or '本集 · 未细分到组',
                    row['usage'],
                    asset.get('priority'),
                    asset.get('source'),
                    asset.get('keywords'),
                    version_id,
                    status,
                ]
            )
            asset_count += 1

        for shot in sorted(shots.keys() | uses.keys() | by_shot.keys()):
            contents = shots.get(shot, {})
            products = file_names(self, f'{self.media}/镜头产物/{episode}/{shot}')
            left = text_parts(contents.get('分镜', ''))
            right = text_parts(contents.get('视频提示词', ''))
            for index in range(max(len(left), len(right))):
                label = shot if index == 0 else f'{shot}（续 {index + 1}）'
                shot_sheet.append(
                    [
                        label,
                        left[index] if index < len(left) else None,
                        right[index] if index < len(right) else None,
                        '、'.join(uses.get(shot, [])) if index == 0 else None,
                        '、'.join(by_shot.get(shot, [])) if index == 0 else None,
                        products if index == 0 else None,
                    ]
                )
        overview.append(
            [
                episode,
                *('已收录' if self.read(p).strip() else '待补' for p in docs[:2]),
                sum(bool(v.get('分镜')) for v in shots.values()),
                sum(bool(v.get('视频提示词')) for v in shots.values()),
                len(tasks),
                asset_count,
                file_names(self, docs[-1]),
            ]
        )
        return book


def text_parts(text):
    # Excel cells have a 32,767 UTF-16 code-unit limit. Split only when required.
    parts = []
    start = units = 0
    for index, char in enumerate(text):
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > 32767:
            parts.append(text[start:index])
            start = index
            units = 0
        units += size
    return [*parts, text[start:]]


def append_text(sheet, label, text):
    parts = text_parts(text)
    for index, part in enumerate(parts):
        sheet.append([label if index == 0 else f'{label}（续 {index + 1}）', part or '待补'])


def file_names(series, relative):
    folder = series.path(relative)
    files = sorted(
        str(file.relative_to(folder)).replace(os.sep, '/')
        for file in folder.rglob('*')
        if file.is_file() and not file.is_symlink()
    )
    return chr(10).join(files) or '待补'


def save_book(series, relative, book):
    for sheet in book:
        sheet.freeze_panes = 'B3' if sheet.title == '项目总览' else 'B2'
        header = 2 if sheet.title == '项目总览' else 1
        sheet.auto_filter.ref = f'A{header}:{get_column_letter(sheet.max_column)}{sheet.max_row}'
        widths = {
            '逐镜对照': (13, 100, 100, 22, 27, 27),
            '本集完整稿': (23, 145),
            '总小说': (18, 145),
            '总剧本': (18, 145),
            '本集资产': (14, 25, 13, 56, 22, 25, 12, 22, 48, 15, 32),
            '资产总表': (14, 25, 13, 56, 16, 15, 29, 12, 22, 48),
            '主题风格': (24, 100, 50),
            '画布布局': (24, 100, 50),
        }.get(
            sheet.title,
            (14, 24, 26, 30, 16, 24, 24, 55, 75, 12, 24, 45)
            if sheet.title in ('人物', '场景', '道具')
            else (24,) * sheet.max_column,
        )
        color = ASSET_COLORS.get(sheet.title, '17365D')
        sheet.sheet_properties.tabColor = color
        for column, width in enumerate(widths, 1):
            sheet.column_dimensions[get_column_letter(column)].width = width
        for row in sheet.iter_rows():
            wrapped = 1
            for cell in row:
                if cell.row == header:
                    cell.fill = PatternFill('solid', fgColor=color)
                    cell.font = Font(color='FFFFFF', bold=True)
                elif sheet.title in ASSET_COLORS:
                    if sheet.title in ('人物', '场景', '道具') and cell.column == 9:
                        cell.fill = PatternFill('solid', fgColor='E5F2E8')
                    elif cell.row % 2 == 0:
                        cell.fill = PatternFill('solid', fgColor='F2F6FA')
                if isinstance(cell.value, str):
                    cell.data_type = 's'
                    width = max(5, widths[cell.column - 1] - 4)
                    line_count = sum(
                        max(
                            1,
                            (sum(2 if unicodedata.east_asian_width(c) in 'WF' else 1 for c in line) + width - 1)
                            // width,
                        )
                        for line in cell.value.split(chr(10))
                    )
                    wrapped = max(wrapped, line_count)
                cell.alignment = Alignment(wrap_text=True, vertical='top')
            sheet.row_dimensions[row[0].row].height = min(390, max(24, wrapped * 17 + 7))
    buffer = BytesIO()
    book.save(buffer)
    atomic(series.path(relative), buffer.getvalue())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('project')
    parser.add_argument('folder')
    parser.add_argument('command', choices=('init', 'save', 'asset', 'refresh'))
    parser.add_argument('--kind')
    parser.add_argument('--file', type=Path)
    parser.add_argument('--episode')
    parser.add_argument('--shot')
    args = parser.parse_args()
    series = Series(args.root, args.project, args.folder)
    if args.command == 'init':
        result = series.init(args.file.read_text(encoding='utf-8-sig') if args.file else None)
    elif args.command == 'refresh':
        result = series.refresh(args.episode)
    elif args.command == 'asset':
        result = series.asset(args.kind, args.file, args.episode, args.shot)
    else:
        result = series.save(args.kind, args.file.read_text(encoding='utf-8-sig'), args.episode, args.shot)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
