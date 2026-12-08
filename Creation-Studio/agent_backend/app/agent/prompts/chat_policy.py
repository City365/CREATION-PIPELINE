"""系统提示组装器（框架层）。

这里只放「顺序与条件分支」：身份 → 应用层政策 → 执行中追加 → 技能选择
→ 技能目录 → 恢复标记 → 本地权限。所有涉及具体领域的文案都在 app_packs/，
不在这个文件里出现「素材 / 分镜 / GenUI / 出图」这类词。

换应用：改 WMD_APP_PACK 指向另一个 pack，这个文件一行不动。

`segments()` 把同一份提示拆成带来源标签的段，`build()` 只是把它拼起来。
拆段是为了「切走的那部分随时能原样取回」：应用层政策原文一个字都不改，
按 id 能单独拿出来看、对比、审阅。
"""

import json

from app.agent.app_packs import current as current_pack
from app.agent.app_packs.framework import IDENTITY as FW_IDENTITY
from app.agent.app_packs.framework import OUTPUT as FW_OUTPUT
from app.agent.app_packs.framework import SUPPLEMENT as FW_SUPPLEMENT

FRAMEWORK = 'framework'
APPLICATION = 'application'


def skill_topics(pack=None):
    return (pack or current_pack()).skill_topics


def selected_topic(skill='', skill_id='', pack=None):
    if skill_id:
        return 'skill:' + skill_id
    return skill_topics(pack).get(skill, '')


def segments(
    pack,
    topic='',
    skill='',
    project_hint='',
    resource_hint='',
    attachments=None,
    checkpoint=False,
    permission=None,
    skill_catalog=None,
    selection=None,
):
    """把系统提示拆成有序的段：每段带 id、所属层、正文。

    layer = framework 表示不随应用变；application 表示换应用就换掉。
    拼起来必须与 build() 逐字节相同——tests/test_app_packs.py 会验。

    selection 是归一份数后的技能清单 [{'name','topic'}]：单选时与老行为逐字节相同，
    多选时明确「按顺序全部生效」，避免模型只挑最后一个。
    """
    out = []

    def add(seg_id, layer, text, enabled=True):
        if text:
            out.append({'id': seg_id, 'layer': layer, 'chars': len(text), 'enabled': enabled, 'text': text})

    # ① 身份与行为基线：应用只提供产品名与它自己的领域词
    add(
        'framework.identity',
        FRAMEWORK,
        FW_IDENTITY.replace('{product}', str(pack.product or '')).replace(
            '{forbidden}', str(pack.forbidden_pipelines or '其他固定流程')
        ),
    )
    # ② 应用层政策段：关掉只是不进提示，原文照样留在这里，随时取回
    for policy in pack.policies:
        add('policy.' + policy.id, APPLICATION, policy.text, enabled=bool(policy.enabled))
    # ③ 执行中追加：通用机制
    add('framework.supplement', FRAMEWORK, FW_SUPPLEMENT)
    # ③b 长交付分份落盘：通用机制（输出上限按步生效，不靠单条消息写完整本）
    add('framework.output', FRAMEWORK, FW_OUTPUT)

    # ④ 技能选择：单选沿用原文，多选明确「按写入顺序全部生效」
    skill_rules = (
        '为技能任务调用 create_task_plan 建立计划，逐步使用 record_step_result 记录实际产出与来源，完成后总结；不输出内部思维链。'
        '交付文件按所选技能规定逐份生成，每次 create_workspace_artifact 只写一份文件，成功保存后再生成下一份；不要在回复里重复整份交付正文。技能允许短篇合并时可合并，但必须保留所有规定分节。进度摘要不能替代实际交付文件。'
    )
    picks = [p for p in (selection or []) if str(p.get('topic') or '')]
    if picks:
        if len(picks) == 1:
            head = (
                '本轮用户明确选择的技能：'
                + str(skill or picks[0].get('name') or '')
                + '。先通过 read_analysis_guidance 读取 topic='
                + str(picks[0]['topic'])
                + ' 的指导，只按所选技能执行，不自动串入其他阶段。'
            )
        else:
            head = (
                '本轮用户明确选择的技能（共 '
                + str(len(picks))
                + ' 个，按写入顺序全部生效）：'
                + '、'.join(str(p.get('name') or p['topic']) for p in picks)
                + '。'
                + '先通过 read_analysis_guidance 逐个读取 '
                + '、'.join('topic=' + str(p['topic']) for p in picks)
                + ' 的指导，'
                + '全部读完再动手：前一个技能的产出是后一个技能的输入，按顺序交付，'
                + '不要只做最后一个，也不要跳读或漏读。'
            )
        add('framework.skill.selected', FRAMEWORK, head + skill_rules + project_hint)
    elif topic:
        add(
            'framework.skill.selected',
            FRAMEWORK,
            '本轮用户明确选择的技能：'
            + skill
            + '。先通过 read_analysis_guidance 读取 topic='
            + topic
            + ' 的指导，只按所选技能执行，不自动串入其他阶段。'
            + skill_rules
            + project_hint,
        )
    else:
        add(
            'framework.skill.none',
            FRAMEWORK,
            '本轮未选择技能：默认不要套用任何创作指南，也不主动把闲聊拉进创作流程。'
            '如果用户这一轮的需求明显就是下面目录里的某个技能（他点名了技能，或任务本身与该技能的简介对得上），'
            '先调用 read_analysis_guidance 读取那份正文，读完再按它执行；只讨论、只出主意时不要读。',
        )

    # ⑤ 技能目录：只是索引，正文一律按需读取
    if skill_catalog:
        rows = []
        for item in skill_catalog[:40]:
            name = str(item.get('name') or '').strip()
            if not name:
                continue
            desc = ' '.join(str(item.get('description') or '').split())[:200]
            topic_id = str(item.get('topic') or '').strip()
            rows.append(
                '- ' + name + ('（topic: ' + topic_id + '）' if topic_id else '') + ('：' + desc if desc else '')
            )
        if rows:
            add(
                'framework.skill.catalog',
                FRAMEWORK,
                '\n【可用技能目录】本会话可用的技能只有这些（名字 + 简介）。'
                '简介只是索引，不是执行依据：要按某个技能干活，必须先调用 read_analysis_guidance 读它的正文，'
                '没读正文之前不要臆测它的规则、步骤和产出格式。读了哪个技能就在回复里说明按哪个技能做。\n'
                + '\n'.join(rows),
            )

    # ⑥ 恢复标记
    if checkpoint:
        add(
            'framework.checkpoint',
            FRAMEWORK,
            '本轮为用户明确恢复的任务，沿用已有计划，只继续未完成步骤；不得重建计划或重复已有交付。',
        )

    # ⑦ 本地权限
    if permission:
        label = str(permission.get('label') or '工作区权限')
        mode = str(permission.get('mode') or 'workspace')
        roots = permission.get('roots') or []
        text = '\n【本地权限】当前档位：' + label + '。' + str(permission.get('hint') or '') + ''
        if mode == 'full':
            text += '可以读写本机任意路径，但 Windows / Program Files / ProgramData\\Microsoft 等系统目录受保护。'
        else:
            text += '允许操作的根目录：' + '、'.join(str(item) for item in roots[:8]) + '。'
        text += (
            '高危命令（格式化、分区、关机、删系统目录、编码载荷、账户后门等）在所有档位都被系统强制阻断，'
            '不要尝试用拼接、编码或换个写法绕过；被阻断时如实说明。'
        )
        text += (
            '用户让你移动、复制、改名、删除、按路径读写或局部编辑文件，或执行命令时，上述档位与根目录已是最新权限信息，无需额外查询 read_permission；'
            '直接调用 list_dir/read_file/edit_file/write_file/make_dir/move_file/copy_file/delete_file/run_command 真的执行并回报绝对路径'
            '（修改已有文件的局部片段优先用 edit_file，读大文件可用 start_line/end_line 按行读取）。'
            '不要把自己的活推回给用户去命令行里做；只有档位确实拒绝时才说明原因，并建议把输入框权限切到更高一档。'
            '写文件、编辑或移动前如果目标已存在，工具会自动备份，照常执行并在回复里提到备份位置。'
        )
        text += (
            '\n【交付方式】要交给用户的文件，必须让它出现在对话里：内容由你直接编写的用 create_workspace_artifact；'
            '由脚本、命令或分片拼装生成、内容不经过你工具参数的文件，落盘后用 publish_artifact 传磁盘绝对路径挂出来。'
            '只写进磁盘、只在回复里说“已保存到某路径”不算交付，用户看不到文件卡片。'
        )
        add('framework.permission', FRAMEWORK, text)

    # ⑧ 尾部：资源上下文与附件元数据
    add(
        'framework.tail',
        FRAMEWORK,
        '\n' + resource_hint + '\n附件元数据（材料）：' + json.dumps(attachments or [], ensure_ascii=False),
    )
    return out


def build(
    pack,
    topic='',
    skill='',
    project_hint='',
    resource_hint='',
    attachments=None,
    checkpoint=False,
    permission=None,
    skill_catalog=None,
    selection=None,
):
    return ''.join(
        part['text']
        for part in segments(
            pack,
            topic=topic,
            skill=skill,
            project_hint=project_hint,
            resource_hint=resource_hint,
            attachments=attachments,
            checkpoint=checkpoint,
            permission=permission,
            skill_catalog=skill_catalog,
            selection=selection,
        )
        if part['enabled']
    )


def system_prompt(
    topic='',
    skill='',
    project_hint='',
    resource_hint='',
    attachments=None,
    checkpoint=False,
    permission=None,
    skill_catalog=None,
    pack=None,
    selection=None,
):
    """签名与原实现一致；pack 为空时取当前应用包（默认创作台）。"""
    return build(
        pack or current_pack(),
        topic=topic,
        skill=skill,
        project_hint=project_hint,
        resource_hint=resource_hint,
        attachments=attachments,
        checkpoint=checkpoint,
        permission=permission,
        skill_catalog=skill_catalog,
        selection=selection,
    )
