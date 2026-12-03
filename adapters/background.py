"""Submit product kits to LiveBG Sticker Studio and import aligned scene layers."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
import time
from zipfile import BadZipFile, ZipFile

from PIL import Image
import requests

from .base import AdapterError, Cancelled, ExecutionContext, SubmissionUnknown, artifact
from .http_projects import _base_url, _get, _multipart, _post, _timeout
from .image_projects import _session


API = '/api/sticker-studio'
_KIT_ID = re.compile(r'kit-[1-3]')
_JOB_ID = re.compile(r'[0-9a-f]{32}')
_MAX_BUNDLE = 96 * 1024 * 1024
_MAX_LAYER = 40 * 1024 * 1024
_LAYERS = (
    ('ai-preview.png', '直播间整图', 'scene'),
    ('ai-background.png', '干净背景', 'background'),
    ('overlay.png', '透明商品与贴片', 'foreground'),
)


def valid_background_id(value) -> bool:
    return isinstance(value, str) and bool(_JOB_ID.fullmatch(value))


def _upload_products(session, base, ctx, count):
    ctx.check_cancelled()
    try:
        with ExitStack() as stack:
            files = [
                ('files', _multipart(stack, ctx.asset('product' if i == 1 else f'product_{i}')))
                for i in range(1, count + 1)
            ]
            with session.post(base + API + '/product-images', files=files, timeout=_timeout(ctx),
                              allow_redirects=False) as response:
                if not 200 <= response.status_code < 300:
                    raise AdapterError(f'新版 LiveBG 商品图上传失败（HTTP {response.status_code}）')
                payload = response.json()
    except (requests.RequestException, ValueError):
        raise AdapterError('新版 LiveBG 商品图上传失败，请检查服务后恢复任务') from None
    upload_id = payload.get('upload_id') if isinstance(payload, dict) else None
    if not valid_background_id(upload_id):
        raise AdapterError('新版 LiveBG 未返回有效的商品图上传编号')
    return upload_id


def _extract_bundle(bundle, destination):
    """Import the three known PNG entries and check that they share one canvas."""
    try:
        sizes = set()
        with ZipFile(bundle) as archive:
            for name, _, layer in _LAYERS:
                entry = archive.getinfo(name)
                if not 0 < entry.file_size <= _MAX_LAYER:
                    raise ValueError
                file = destination / name
                with archive.open(entry) as src, file.open('wb') as dst:
                    shutil.copyfileobj(src, dst)
                with Image.open(file, formats=['PNG']) as image:
                    if not all(2 <= value <= 4096 for value in image.size):
                        raise ValueError
                    sizes.add(image.size)
                    if layer == 'foreground':
                        low, high = image.convert('RGBA').getchannel('A').getextrema()
                        if low > 32 or high < 170:
                            raise ValueError
                    else:
                        image.verify()
        if len(sizes) != 1:
            raise ValueError
    except (BadZipFile, KeyError, OSError, ValueError, SyntaxError, RuntimeError, Image.DecompressionBombError):
        raise AdapterError('新版 LiveBG 套装缺少有效的同尺寸背景、透明层或整图') from None


def _export_kit(session, endpoint, kit_id, copy, ctx, multiple):
    ctx.check_cancelled()
    try:
        with TemporaryDirectory(prefix='livebg-', dir=ctx.workdir) as tmp:
            stage = Path(tmp)
            bundle = stage / 'kit.zip'
            with session.post(f'{endpoint}/{kit_id}/render', params={'format': 'zip'}, json={'copy': copy},
                              stream=True, allow_redirects=False, timeout=_timeout(ctx)) as response:
                if not 200 <= response.status_code < 300:
                    raise AdapterError(f'新版 LiveBG 套装导出失败（HTTP {response.status_code}）')
                size = 0
                with bundle.open('wb') as stream:
                    for chunk in response.iter_content(1024 * 1024):
                        ctx.check_cancelled()
                        size += len(chunk)
                        if size > _MAX_BUNDLE:
                            raise AdapterError('新版 LiveBG 套装超过保存大小限制')
                        stream.write(chunk)
            _extract_bundle(bundle, stage)
            ctx.check_cancelled()
            folder = ctx.workdir / kit_id
            folder.mkdir(exist_ok=True)
            suffix = f' {kit_id.removeprefix("kit-")}' if multiple else ''
            result = []
            for filename, label, layer in _LAYERS:
                path = folder / filename
                (stage / filename).replace(path)
                result.append({**artifact(path, label + suffix, 'image'), 'reuse_role': None,
                               'scene_group': kit_id, 'scene_layer': layer,
                               'composition_ready': layer == 'scene'})
            return result
    except requests.RequestException:
        raise AdapterError('新版 LiveBG 套装下载中断，可恢复原任务') from None


class BackgroundAdapter:
    def execute(self, job: dict, ctx: ExecutionContext) -> dict:
        options = job['options']
        identity = job.get('remote_job_id')
        if options.get('scene_mode') != 'product' or (identity and not valid_background_id(identity)):
            raise AdapterError('旧版布景任务无法在新版服务恢复，已有素材仍可使用。请生成新的商品定制计划')
        base = _base_url(ctx.settings.background_url)
        with _session() as session:
            if not identity:
                if job.get('submission_intent'):
                    raise SubmissionUnknown('请在新版 LiveBG 核对商品定制批次编号')
                identity = self._submit(session, base, options, ctx)
            endpoint = f'{base}{API}/jobs/{identity}'
            deadline = time.monotonic() + 45 * 60
            while time.monotonic() < deadline:
                remote = _get(session, endpoint, ctx)
                if remote.get('id') != identity or remote.get('mode') != 'product':
                    raise AdapterError('原批次编号或素材类型与当前商品定制任务不匹配')
                status = remote.get('status')
                if status in ('done', 'interrupted', 'error'):
                    return self._collect(session, endpoint, remote, options, ctx)
                if status != 'running':
                    raise AdapterError('新版 LiveBG 返回了未知任务状态')
                text = '正在分析商品与设计素材' if remote.get('phase') == 'planning' else '正在生成布景与商品贴片'
                ctx.update(progress=text)
                ctx.sleep(ctx.settings.poll_interval)
        raise AdapterError('等待新版 LiveBG 超时，可恢复查询同一批次')

    def _submit(self, session, base, options, ctx):
        ctx.update(progress='正在上传商品图')
        upload_id = _upload_products(session, base, ctx, options['product_count'])
        params = {'provider': 'runninghub', 'count': options['count'], 'product_upload_id': upload_id,
                  'style_note': options['style_note'], 'display_layout': options['display_layout'],
                  'include_backdrop': True, 'include_foreground': True}
        response = _post(session, base + API + '/jobs', ctx, params=params)
        identity = response.get('id')
        if not valid_background_id(identity):
            raise SubmissionUnknown('新版 LiveBG 未返回有效的批次编号，请核对原工作台')
        ctx.update(remote_job_id=identity, submission_intent=False, progress='已提交新版 LiveBG 商品定制')
        return identity

    def _collect(self, session, endpoint, remote, options, ctx):
        ctx.update(progress='正在导入背景、透明商品与贴片')
        copy = {key: options[key] for key in ('headline', 'subhead') if options.get(key)}
        artifacts = []
        completed = 0
        last_error = ''
        for kit in remote.get('kits') or []:
            if not isinstance(kit, dict) or kit.get('status') != 'done':
                continue
            kit_id = kit.get('id')
            if not isinstance(kit_id, str) or not _KIT_ID.fullmatch(kit_id):
                continue
            if any(image['scene_group'] == kit_id for image in artifacts):
                continue
            try:
                artifacts.extend(_export_kit(session, endpoint, kit_id, copy, ctx, options['count'] > 1))
            except Cancelled:
                raise
            except AdapterError as error:
                last_error = str(error)
                continue
            completed += 1
            ctx.update(artifacts=list(artifacts))
        ctx.check_cancelled()
        if not artifacts:
            raise AdapterError(last_error or '新版 LiveBG 未返回可用的商品定制套装，请查看原批次')
        partial = completed < options['count'] or remote['status'] != 'done'
        note = f'已导入 {completed}/{options["count"]} 套。{last_error or "可在新版 LiveBG 查看其余套装状态。"}' if partial else ''
        return {'artifacts': artifacts, 'quality_status': 'needs_review' if partial else 'not_checked',
                'details': {'quality_note': note}}
