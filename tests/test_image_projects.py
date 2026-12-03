"""Exercise the image workflows through the workbench API."""
from io import BytesIO
from uuid import uuid4
from zipfile import ZipFile

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
import pytest
import requests

from video_agent_studio.app import create_app
from video_agent_studio.adapters.base import artifact
from video_agent_studio.config import Settings

from video_agent_studio.tests.test_http_projects import response
from video_agent_studio.tests.test_integration import execute, plan, session, upload, wait_job


@pytest.fixture
def workbench(tmp_path, monkeypatch):
    def unexpected_request(*args, **kwargs):
        pytest.fail('Unexpected backend request')

    monkeypatch.setattr(requests.Session, 'request', unexpected_request)
    settings = Settings(data_dir=tmp_path, planner_mode='rules', poll_interval=0.01)
    app = create_app(settings, check_tools=False)
    with TestClient(app) as client:
        client.headers['X-App-Token'] = client.get('/api/settings').json()['app_token']
        yield client, app, settings, monkeypatch


def png_response():
    buffer = BytesIO()
    Image.new('RGB', (8, 12), 'white').save(buffer, format='PNG')
    return response(chunks=[buffer.getvalue()])


def test_legacy_background_plan_requires_a_new_plan(workbench):
    client, app, _, _ = workbench
    identity = session(client)
    proposal = {'id': 'old-background-plan', 'session_id': identity, 'tool': 'background',
                'options': {'scene_mode': 'reference'}, 'ready': True, 'asset_ids': {}}
    app.state.store.put('plans', proposal)
    reply = execute(client, proposal['id'])
    assert reply.status_code == 409 and '旧版布景计划' in reply.json()['detail']
    assert app.state.store.list('jobs', identity) == []


def test_reuse_selected_result_for_look_and_talking_even_if_batch_order_changes(workbench):
    client, app, settings, _ = workbench
    identity = session(client)
    portrait = plan(client, identity, '生成两张坐姿人像。', tool='portrait_image')
    store = app.state.store
    job = store.create_job(portrait, 'reuse-reference-test')
    folder = settings.data_dir / 'jobs' / job['id']
    folder.mkdir(parents=True)
    first, second = folder / 'first.png', folder / 'second.png'
    Image.new('RGB', (8, 12), 'red').save(first)
    Image.new('RGB', (8, 12), 'blue').save(second)
    first_image, second_image = artifact(first, '人像 1', 'image'), artifact(second, '人像 2', 'image')
    job_url = f'/api/jobs/{job["id"]}'
    store.update('jobs', job['id'], state='running', artifacts=[second_image])
    early = client.get(job_url).json()['artifacts'][0]
    store.update('jobs', job['id'], state='completed', artifacts=[first_image, second_image])
    images = client.get(job_url).json()['artifacts']
    assert early['url'] == images[1]['url'] and early['reference_url'] == images[1]['reference_url']

    selected = client.post(early['reference_url'])
    assert selected.status_code == 200 and 'path' not in selected.json()
    selected = selected.json()
    with Image.open(BytesIO(client.get(selected['url']).content)) as image:
        assert image.getpixel((0, 0)) == (0, 0, 255)
    look = plan(client, identity, '用 Qwen 换发型。', tool='qwen_image')
    assert look['ready'] and look['asset_ids']['reference'] == selected['id']

    other = client.post(images[0]['reference_url']).json()
    detail = client.get(f'/api/sessions/{identity}').json()
    assert [asset['id'] for asset in detail['assets']] == [other['id'], selected['id']]
    assert client.post(early['reference_url']).json()['id'] == selected['id']
    talking = plan(client, identity, '口播文案：大家好！', tool='talking')
    assert talking['ready'] and talking['asset_ids']['reference'] == selected['id']
    detail = client.get(f'/api/sessions/{identity}').json()
    assert [asset['id'] for asset in detail['assets']] == [selected['id'], other['id']]


@pytest.mark.parametrize('partial', [False, True])
def test_qwen_submits_uploaded_slots_and_preserves_confirmed_images(workbench, partial):
    client, app, settings, monkeypatch = workbench
    identity = session(client)
    proposal = plan(client, identity, '用 Qwen 给参考人物换装，生成两张 3:4 图片。')
    assert proposal['tool'] == 'qwen_image' and not proposal['ready']
    for role in ('reference', 'costume', 'pose', 'hair'):
        assert upload(client, identity, role).status_code == 200
    proposal = plan(client, identity, '继续')
    assert proposal['ready'] and proposal['options']['count'] == 2

    uploaded = []
    submitted = []
    backend_jobs = [str(uuid4()) for _ in range(1 if partial else 2)]

    def backend(self, method, url, **kwargs):
        assert url.startswith(settings.qwen_image_url)
        if method == 'POST' and url.endswith('/api/uploads'):
            assert kwargs['data'].startswith(b'\xff\xd8')
            uploaded.append(str(uuid4()))
            return response({'upload': uploaded[-1]}, 201)
        if method == 'POST' and url.endswith('/api/jobs'):
            submitted.append(kwargs['json'])
            return response({'jobs': [{'id': job} for job in backend_jobs]}, 202)
        if method == 'GET' and url.endswith('/image'):
            assert url.split('/')[-2] in backend_jobs
            return png_response()
        assert method == 'GET' and url.split('/')[-1] in backend_jobs
        return response({'state': 'success', 'image': 'https://unexpected.example/image'})

    monkeypatch.setattr(requests.Session, 'request', backend)
    job = execute(client, proposal['id']).json()
    saved = wait_job(client, app, job['id'], ('failed' if partial else 'completed',))
    assert len(submitted) == 1
    assert submitted[0]['references'] == dict(zip(('portrait', 'costume', 'pose', 'hair'),
                                                 ({'upload': item} for item in uploaded)))
    assert submitted[0]['ratio'] == '3:4'
    assert len(saved['artifacts']) == len(backend_jobs)
    attachment = client.get(saved['artifacts'][0]['url'] + '?download=true')
    assert attachment.headers['content-type'] == 'image/png'
    assert attachment.headers['content-disposition'].startswith('attachment')
    if partial:
        assert client.post(f'/api/jobs/{job["id"]}/resume', json={}).status_code == 200
        wait_job(client, app, job['id'], ('failed',))
        assert len(submitted) == 1


def test_portrait_lost_response_retries_original_uuid_then_downloads_batch(workbench):
    client, app, settings, monkeypatch = workbench
    identity = session(client)
    proposal = plan(client, identity, '生成两张白底的欧美通勤坐姿人像，画幅9:16。')
    assert proposal['tool'] == 'portrait_image' and proposal['ready'] and proposal['asset_ids'] == {}
    submitted = []
    child = uuid4().hex

    def backend(self, method, url, **kwargs):
        assert url.startswith(settings.portrait_image_url)
        if url.endswith('/api/settings'):
            return response({'token': 'test-token'})
        if method == 'POST' and url.endswith('/api/jobs'):
            assert kwargs['headers'] == {'X-App-Token': 'test-token'}
            submitted.append(kwargs['json'])
            if len(submitted) == 1:
                raise requests.Timeout()
            return response({'batch_ids': [submitted[0]['request_id'], child]})
        if '/images/' in url:
            assert url.endswith('/images/image-1.png')
            return png_response()
        assert method == 'GET' and url.split('/')[-1] in (submitted[0]['request_id'], child)
        return response({'status': 'completed', 'images': ['image-1.png']})

    monkeypatch.setattr(requests.Session, 'request', backend)
    job = execute(client, proposal['id']).json()
    wait_job(client, app, job['id'], ('failed',))
    assert client.post(f'/api/jobs/{job["id"]}/resume', json={}).status_code == 200
    saved = wait_job(client, app, job['id'])
    assert submitted[0] == submitted[1]
    assert {k: submitted[0][k] for k in ('request_id', 'count', 'background', 'region', 'style', 'aspect')} == {
        'request_id': job['id'], 'count': 2, 'background': 'white', 'region': 'western', 'style': 'office', 'aspect': '9:16',
    }
    assert [a['label'] for a in saved['artifacts']] == ['人像 1', '人像 2']


def test_qwen_ambiguous_submission_requires_existing_job_binding(workbench):
    client, app, settings, monkeypatch = workbench
    identity = session(client)
    assert upload(client, identity, 'reference').status_code == 200
    proposal = plan(client, identity, '用 H3 Image 改发型，出一张。')
    assert proposal['options']['model'] == 'h3-image'
    remote = str(uuid4())
    submitted = []

    def backend(self, method, url, **kwargs):
        assert url.startswith(settings.qwen_image_url)
        if url.endswith('/api/uploads'):
            return response({'upload': str(uuid4())}, 201)
        if url.endswith('/api/jobs'):
            submitted.append(kwargs['json'])
            raise requests.Timeout()
        if url.endswith(f'/{remote}/image'):
            return png_response()
        assert url.endswith(f'/{remote}')
        return response({'state': 'success'})

    monkeypatch.setattr(requests.Session, 'request', backend)
    job = execute(client, proposal['id']).json()
    saved = wait_job(client, app, job['id'], ('submission_unknown',))
    assert saved['backend_url'] == settings.qwen_image_url + '/'
    endpoint = f'/api/jobs/{job["id"]}/resume'
    assert client.post(endpoint, json={}).status_code == 409
    assert client.post(endpoint, json={'remote_job_id': 'not-a-uuid'}).status_code == 409
    assert client.post(endpoint, json={'remote_job_id': remote}).status_code == 200
    wait_job(client, app, job['id'])
    assert len(submitted) == 1


def _png(image):
    buffer = BytesIO()
    image.save(buffer, 'PNG')
    return buffer.getvalue()


def _background_zip():
    background = Image.new('RGB', (1440, 2560), 'gray')
    foreground = Image.new('RGBA', background.size)
    ImageDraw.Draw(foreground).rectangle((420, 2000, 1020, 2530), fill='red')
    whole = background.copy()
    whole.paste(foreground, mask=foreground.getchannel('A'))
    data = BytesIO()
    with ZipFile(data, 'w') as archive:
        archive.writestr('ai-preview.png', _png(whole))
        archive.writestr('ai-background.png', _png(background))
        archive.writestr('overlay.png', _png(foreground))
        # This separately exported cropped cutout must never replace the full-canvas overlay.
        archive.writestr('components/scene_fg.png', _png(Image.new('RGBA', (16, 24), 'red')))
    return data.getvalue()


@pytest.mark.parametrize('outcome', ['done', 'partial', 'lost_receipt'])
def test_background_material_kits_keep_new_layers_and_support_composition(workbench, outcome):
    client, app, settings, monkeypatch = workbench
    identity = session(client)
    count = 3 if outcome == 'partial' else 1
    request = (f'用两张商品图做直播布景，生成{count}套。使用阶梯展台。'
               '风格：暖色木质。主标题：夏日轻装。副标题：轻薄透气')
    proposal = plan(client, identity, request)
    assert proposal['tool'] == 'background' and not proposal['ready']
    for color in ('red', 'blue'):
        product = _png(Image.new('RGB', (128, 192), color))
        upload_result = upload(client, identity, 'product', color + '.png', product)
        assert upload_result.status_code == 200
    proposal = plan(client, identity, '继续')
    assert proposal['ready']
    assert set(proposal['asset_ids']) == {'product', 'product_2'}
    assert proposal['options']['scene_mode'] == 'product'
    assert proposal['options']['count'] == count

    remote = uuid4().hex
    upload_id = uuid4().hex
    prefix = '/api/sticker-studio'
    issued, exports, uploaded = [], [], []
    zip_data = _background_zip()

    def backend(self, method, url, **kwargs):
        assert url.startswith(settings.background_url)
        path = url.removeprefix(settings.background_url)
        if method == 'GET' and path == f'{prefix}/config':
            return response({'source': 'runninghub', 'providers': {'runninghub': True}})
        if method == 'POST' and path == f'{prefix}/product-images':
            for field, (_, file, mime) in kwargs['files']:
                assert field == 'files' and mime == 'image/png'
                with Image.open(file) as image:
                    uploaded.append(image.getpixel((0, 0)))
            return response({'upload_id': upload_id, 'images': []})
        if method == 'POST' and path == f'{prefix}/jobs':
            issued.append(kwargs['params'])
            if outcome == 'lost_receipt':
                raise requests.Timeout()
            return response({'id': remote}, 202)
        if method == 'GET' and path == f'{prefix}/jobs/{remote}':
            kits = [{'id': 'kit-1', 'status': 'done'}]
            kits.extend({'id': f'kit-{index}', 'status': 'error'} for index in range(2, count + 1))
            return response({'id': remote, 'mode': 'product', 'status': 'done', 'count': count, 'kits': kits})
        assert method == 'POST' and path == f'{prefix}/jobs/{remote}/kit-1/render'
        assert kwargs['params'] == {'format': 'zip'} and kwargs['stream']
        exports.append(kwargs['json'])
        archive = response(chunks=[zip_data[:128], zip_data[128:]])
        archive.headers = {'Content-Type': 'application/zip'}
        return archive

    monkeypatch.setattr(requests.Session, 'request', backend)
    job = execute(client, proposal['id']).json()
    if outcome == 'lost_receipt':
        wait_job(client, app, job['id'], ('submission_unknown',))
        resume = f'/api/jobs/{job["id"]}/resume'
        assert client.post(resume, json={}).status_code == 409
        assert client.post(resume, json={'remote_job_id': 'abc'}).status_code == 409
        assert client.post(resume, json={'remote_job_id': remote}).status_code == 200
    saved = wait_job(client, app, job['id'])
    assert uploaded == [(255, 0, 0), (0, 0, 255)]
    assert issued == [{'provider': 'runninghub', 'count': count, 'product_upload_id': upload_id,
                       'style_note': '暖色木质', 'display_layout': 'tiered', 'include_backdrop': True,
                       'include_foreground': True}]
    assert exports == [{'copy': {'headline': '夏日轻装', 'subhead': '轻薄透气'}}]
    assert saved['remote_job_id'] == remote
    assert len(saved['artifacts']) == 3
    layers = {item['scene_layer']: item for item in saved['artifacts']}
    assert set(layers) == {'scene', 'background', 'foreground'}
    assert {item['scene_group'] for item in layers.values()} == {'kit-1'}
    suffix = ' 1' if count == 3 else ''
    assert layers['scene']['label'] == f'直播间整图{suffix}'
    assert layers['background']['label'] == f'干净背景{suffix}'
    assert layers['foreground']['label'] == f'透明商品与贴片{suffix}'
    assert layers['scene']['composition_ready'] is True
    for layer in ('background', 'foreground'):
        assert 'reference_url' not in layers[layer]
    foreground = client.get(layers['foreground']['url'] + '?download=true')
    with Image.open(BytesIO(foreground.content)) as image:
        assert image.size == (1440, 2560)
        assert image.getchannel('A').getextrema() == (0, 255)
        assert image.getpixel((720, 2200)) == (255, 0, 0, 255)
    assert len(client.get(f'/api/sessions/{identity}/composition').json()['scenes']) == 1
    if outcome == 'partial':
        assert saved['quality_status'] == 'needs_review'
        assert saved['details']['quality_note']
