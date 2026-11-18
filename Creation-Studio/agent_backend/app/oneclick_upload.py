"""Bounded, in-memory text/ZIP uploads shared by SQL and legacy workflows."""
import io
import re
import stat
import zipfile
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile


def upload_router(project_dependency):
    router = APIRouter(tags=['oneclick-upload'])

    @router.post('/upload')
    async def upload_input(files: list[UploadFile] = File(...), project=Depends(project_dependency)):
        output = []
        total = 0
        names = set()
        def add(name, raw):
            nonlocal total
            name = name.replace(chr(92), '/')
            if name.startswith('/') or ':' in name or any(p in ('.','..') for p in name.split('/')):
                raise HTTPException(422, '文件路径无效')
            if not name.lower().endswith(('.txt','.md')):
                raise HTTPException(422, '仅支持 TXT、Markdown 或包含这些文件的 ZIP')
            if name in names:
                raise HTTPException(422, '存在重名文件，请整理后上传')
            names.add(name)
            total += len(raw)
            if total > 12000000 or len(raw)>2000000 or len(output)>=500:
                raise HTTPException(413, '文件超过限制：单文件 2MB，总计 12MB，最多 500 份')
            try:
                text = raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                try:
                    text = raw.decode('gb18030')
                except UnicodeDecodeError:
                    raise HTTPException(422, '文本编码无法识别，请转为 UTF-8')
            output.append({'name':name,'content':text})
        for file in files:
            raw = await file.read(12000001)
            if len(raw)>12000000:
                raise HTTPException(413, '上传文件超过 12MB')
            name = file.filename or ''
            if name.lower().endswith('.zip'):
                try:
                    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                        entries = archive.infolist()
                        if len(entries)>1000:
                            raise HTTPException(413, '压缩包文件过多')
                        for entry in sorted(entries,key=lambda e:[int(p) if p.isdigit() else p.casefold() for p in re.split(r'(\d+)',e.filename)]):
                            if entry.is_dir() or entry.filename.startswith('__MACOSX/') or entry.filename.split('/')[-1].startswith('.'):
                                continue
                            if stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1:
                                raise HTTPException(422, '不支持符号链接或加密 ZIP')
                            if entry.file_size>2000000 or total+entry.file_size>12000000:
                                raise HTTPException(413, '解压后的文本超过限制')
                            add(entry.filename,archive.read(entry))
                except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
                    raise HTTPException(422, 'ZIP 无法读取，请检查压缩包')
            else:
                add(name,raw)
        if not output:
            raise HTTPException(422, '未找到可用文本文件')
        return {'files':output}

    return router
