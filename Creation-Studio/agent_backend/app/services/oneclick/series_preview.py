"""Inventory legacy paths without modifying the source tree or its SQLite databases."""

import argparse
import csv
import json
import re
from collections import Counter
from pathlib import Path

from app.persistence.engine import query_readonly


def rows(root, relative, query):
    return query_readonly(root / relative, query)


def proposed(relative, owners):
    parts = relative.split('/')
    base = parts[-1]
    episode = next((x for x in parts if re.fullmatch(r'EP[0-9]{3,}', x)), '')
    if len(parts) >= 4 and (parts[:2] in (['assets', '分镜'], ['assets', '任务'], ['project', 'series'])):
        owner = owners.get(parts[2])
        if owner and episode:
            prefix = f'project/{owner}'
            if base == '剧本.md':
                return f'{prefix}/剧本/分集/{episode}.md', '归属待确认'
            if base in ('分镜.md', '视频提示词.md'):
                kind = base[:-3]
                return f'{prefix}/{kind}/{episode}/{kind}合集.md', '先核对逐镜拆分'
            if base == '视频任务参数.json':
                return f'{prefix}/任务/{episode}/生成任务.json', '先校验导入格式'
    if parts[0].endswith('_资产图'):
        owner = parts[0].removesuffix('_资产图')
        return f'assets/{owner}/参考素材/{base}', '人工确认素材分类'
    if parts[0] == '夹层_第一集全流程工程包':
        prefix = 'project/夹层'
        if '分集剧本' in base:
            return f'{prefix}/剧本/分集/EP001.md', '核对导入与现存剧本版本，原包保留'
        if '分镜剧本' in base:
            return f'{prefix}/分镜/EP001/分镜合集.md', '核对逐镜拆分，原包保留'
        if 'H3视频提示词' in base:
            return f'{prefix}/视频提示词/EP001/原始分组/{base}', '核对逐镜拆分，原包保留'
        if base.endswith('批量任务.json'):
            return f'{prefix}/任务/EP001/生成任务.json', '先校验导入和素材引用，原包保留'
        if len(parts) > 2 and parts[1] == '02_资产与设定':
            kind = {'场景四格图': '场景', '角色定妆图': '角色'}.get(parts[2])
            if kind:
                return f'assets/夹层/{kind}/' + '/'.join(parts[3:]), '核对同名和内容版本，原包保留'
            if base.endswith('.txt'):
                return f'{prefix}/资产关联/原始清单/{base}', '映射标准关联表，原包保留'
        return '', '原包保留，人工核对夹层 EP001 文件与版本'
    if parts[:2] == ['一键成片', '已删除任务'] or parts[:2] == ['.workspace', '版本']:
        return relative, '保留历史'
    if len(parts) == 1 and base.endswith('.py'):
        return f'智能体工作区/脚本/{base}', '先核对脚本硬编码地址'
    return '', '保留原处，归属待核对'


def inventory(root, output):
    root = root.resolve(strict=True)
    output = output.resolve()
    if output.is_relative_to(root):
        raise ValueError('报告必须写到源工作区之外')
    catalog = dict(
        (rel, (fid, digest, version))
        for rel, fid, digest, version in rows(
            root, '.workspace/catalog.sqlite', 'SELECT relative_path,file_id,digest,version FROM files'
        )
    )
    tasks = rows(root, 'project/production.sqlite', 'SELECT id,title FROM production_tasks')
    owners = {key: re.sub(r'[<>:"/\|?*]', '_', title).strip(' .') for key, title in tasks}
    links = dict(
        rows(
            root,
            'project/production.sqlite',
            "SELECT file_id,group_concat(task_id || '/' || episode_id || '/' || name, ' | ') "
            'FROM production_document_files GROUP BY file_id',
        )
    )
    duplicates = Counter(value[1] for value in catalog.values())
    items = []
    for file in sorted(root.rglob('*')):
        if file.is_symlink() or getattr(file, 'is_junction', lambda: False)() or not file.is_file():
            continue
        relative = file.relative_to(root).as_posix()
        target, status = proposed(relative, owners)
        fid, digest, version = catalog.get(relative, ('', '', ''))
        items.append([relative, target, status, fid, digest, version, duplicates.get(digest, 0)])
    for relative in sorted(catalog.keys() - {item[0] for item in items}):
        fid, digest, version = catalog[relative]
        items.append([relative, '', '索引存在，实体缺失', fid, digest, version, duplicates[digest]])
    claims = Counter(row[1].casefold() for row in items if row[1])
    with output.open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(
            (
                '现路径',
                '候选路径',
                '处理状态',
                '原文件ID',
                '索引摘要',
                '当前版本',
                '同摘要索引数',
                '目标冲突',
                '一键成片引用',
            )
        )
        for item in items:
            target = item[1]
            occupied = target and target != item[0] and (root / target).exists()
            writer.writerow([*item, '有' if occupied or claims[target.casefold()] > 1 else '', links.get(item[3], '')])
    print(
        json.dumps(
            {
                'items': len(items),
                'proposed': sum(bool(r[1] and r[0] != r[1]) for r in items),
                'indexed_duplicate_groups': sum(n > 1 for n in duplicates.values()),
                'target_conflicts': sum(n > 1 for n in claims.values()),
            }
        )
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    inventory(args.root, args.output)
