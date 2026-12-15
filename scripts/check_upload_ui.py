"""Check real and explicitly simulated frontend flows; no paid model calls.

Set VIDNOTE_TEST_PG_URL to a disposable PostgreSQL database. Local Chrome required.
Screenshots default to data/browser_checks; VIDNOTE_BROWSER_ARTIFACT_DIR overrides it.
"""
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
import json
import os
import socket
import subprocess
import threading
import time
from urllib.parse import urlsplit

import uvicorn
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import text

from vidnote.adapters.db import JobRepository, make_postgres_engine
from vidnote.adapters.db.job_artifacts import UploadArtifacts
from vidnote.application.jobs import JobWorker
from vidnote.application.uploads import UploadPipeline
from vidnote.config import load_config
from vidnote.extract.media import find_ffmpeg
from vidnote.web import create_app, initialize


def check_browser(browser, origin, video, stop, worker_thread, output):
    errors, failures = [], []
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    page.on("response", lambda response: failures.append(response.status) if response.status >= 500 else None)
    page.goto(origin + '/#/new')
    page.set_input_files('#video', str(video))
    page.locator('#start').click()
    page.locator('.badge.succeeded').wait_for(timeout=20000)
    page.get_by_role('link', name='阅读笔记', exact=True).click()
    expect(page.locator('#manual')).to_contain_text('<script>')
    assert page.evaluate('window.pwned === undefined')
    page.get_by_role('button', name='原文依据', exact=True).click()
    expect(page.locator('#sources')).to_contain_text('00:02')
    with page.expect_download() as downloaded:
        page.locator('#download').click()
    assert downloaded.value.suggested_filename == 'learning-manual.md'
    page.goto(origin + '/#/tasks')
    page.get_by_role('button', name='删除', exact=True).click()
    page.get_by_role('dialog').get_by_role('button', name='删除任务', exact=True).click()
    expect(page.locator('.job')).to_have_count(0)
    stop.set(); worker_thread.join(timeout=5)
    page.goto(origin + '/#/new'); page.set_input_files('#video', str(video)); page.locator('#start').click()
    page.get_by_role('button', name='取消', exact=True).click()
    page.get_by_role('dialog').get_by_role('button', name='取消分析', exact=True).click()
    expect(page.locator('.badge')).to_have_text('已取消')
    page.get_by_role('button', name='删除', exact=True).click()
    page.get_by_role('dialog').get_by_role('button', name='删除任务', exact=True).click()
    expect(page.locator('.job')).to_have_count(0)
    assert not errors, errors
    assert not failures, failures
    page.close()

    demo = browser.new_page(viewport={"width": 900, "height": 820})
    demo_calls = []
    demo.on('pageerror', lambda error: errors.append(str(error)))
    demo.on('console', lambda message: errors.append(message.text) if message.type == 'error' else None)
    demo.on('request', lambda request: demo_calls.append(request.url) if urlsplit(request.url).path.startswith('/api/') else None)
    demo.goto(origin + '/?demo=1#/overview')
    expect(demo.locator('.metric').first.locator('strong')).to_have_text('2')
    expect(demo.locator('#demo-banner')).to_be_visible()

    def capture(name, selector='#content > section'):
        demo.locator('#notice').evaluate('(node) => { node.hidden = true; }')
        demo.evaluate('document.activeElement?.blur()')
        if name == 'mobile':
            demo.screenshot(path=str(output / f'{name}.png'), animations='disabled')
        else:
            bounds = demo.locator(selector).bounding_box()
            bounds['height'] = min(bounds['height'], 760)
            demo.screenshot(path=str(output / f'{name}.png'), clip=bounds, animations='disabled')

    capture('overview')
    demo.locator('#main-nav a[data-route="new"]').click()
    expect(demo.locator('#video')).to_be_attached(); capture('new')
    demo.set_input_files('#video', {'name':'bad.txt','mimeType':'text/plain','buffer':b'not video'})
    expect(demo.locator('#start')).to_be_disabled()
    expect(demo.locator('#file-error')).to_contain_text('MP4')
    demo.locator('#main-nav a[data-route="tasks"]').click()
    expect(demo.locator('.job')).to_have_count(4)
    demo.get_by_role('combobox', name='按任务状态筛选').select_option('failed')
    expect(demo.locator('.job')).to_have_count(1)
    expect(demo.locator('.badge')).to_have_text('分析失败')
    demo.get_by_role('combobox', name='按任务状态筛选').select_option('all')
    demo.get_by_role('searchbox', name='搜索分析任务').fill('完全没有匹配的词')
    expect(demo.get_by_text('没有匹配的任务', exact=True)).to_be_visible()
    demo.get_by_role('searchbox', name='搜索分析任务').fill(''); capture('tasks')
    demo.locator('.job-title').nth(2).click()
    expect(demo.locator('.steps')).to_be_visible(); capture('detail')
    demo.locator('#main-nav a[data-route="library"]').click()
    expect(demo.locator('.notebook')).to_have_count(2); capture('library')
    demo.get_by_role('link', name='开始阅读').first.click()
    expect(demo.locator('#manual')).to_be_visible(); capture('reader','.reading-surface')
    demo.get_by_role('button', name='原文依据', exact=True).click()
    expect(demo.locator('#sources')).to_contain_text('01:16'); capture('sources','#source-panel')
    assert demo.locator('.reader-toc a').count() >= 3
    demo.locator('.reader-toc a').first.click()
    assert demo.evaluate("document.activeElement.id.startsWith('chapter-')")
    demo.locator('#main-nav a[data-route="usage"]').click()
    expect(demo.locator('.quota-number')).to_contain_text('42'); capture('usage')
    demo.locator('#main-nav a[data-route="settings"]').click()
    expect(demo.get_by_role('heading', name='模型与数据')).to_be_visible(); capture('settings')
    demo.get_by_label('深色', exact=True).check()
    assert demo.locator('html').get_attribute('data-theme') == 'dark'
    demo.reload(); expect(demo.get_by_role('heading', name='模型与数据')).to_be_visible()
    assert demo.locator('html').get_attribute('data-theme') == 'dark'
    demo.get_by_label('笔记字号').select_option('large')
    assert demo.locator('html').get_attribute('data-reading-size') == 'large'
    demo.get_by_label('浅色', exact=True).check(); demo.get_by_label('笔记字号').select_option('normal')

    for path, heading, picture in [('login','欢迎回来','login'),('register','创建学习空间','register'),('forgot','找回密码','forgot')]:
        demo.goto(origin + f'/?demo=1#/{path}')
        expect(demo.get_by_role('heading', name=heading, exact=True)).to_be_visible(); capture(picture,'.auth-card')
    demo.get_by_label('邮箱', exact=True).fill('student@example.com')
    demo.get_by_role('button', name='申请恢复', exact=True).click()
    expect(demo.get_by_role('heading', name='恢复申请已处理')).to_be_visible()
    demo.get_by_role('link', name='继续演示重置密码').click()
    demo.get_by_label('密码', exact=True).fill('new-demo-password')
    demo.get_by_label('确认密码', exact=True).fill('different-demo-password')
    demo.get_by_role('button', name='保存新密码').click()
    assert not demo.locator('form').evaluate('(form) => form.checkValidity()')
    demo.get_by_label('确认密码', exact=True).fill('new-demo-password')
    demo.get_by_role('button', name='保存新密码').click()
    expect(demo.get_by_role('heading', name='欢迎回来', exact=True)).to_be_visible()
    demo.get_by_label('邮箱', exact=True).fill('student@example.com')
    demo.get_by_label('密码', exact=True).fill('new-demo-password')
    demo.get_by_role('button', name='登录', exact=True).click()
    expect(demo.locator('.metrics')).to_be_visible()
    demo.goto(origin + '/?demo=1#/register')
    demo.get_by_label('邀请码', exact=True).fill('WRONG')
    demo.get_by_label('邮箱', exact=True).fill('student@example.com')
    demo.get_by_label('密码', exact=True).fill('new-demo-password')
    demo.get_by_label('确认密码', exact=True).fill('new-demo-password')
    demo.get_by_role('button', name='创建账户', exact=True).click()
    expect(demo.locator('.field-error')).to_contain_text('VIDNOTE-DEMO')
    demo.get_by_label('邀请码', exact=True).fill('VIDNOTE-DEMO')
    demo.get_by_role('button', name='创建账户', exact=True).click()
    expect(demo.get_by_role('heading', name='验证你的邮箱', exact=True)).to_be_visible()
    demo.get_by_role('button', name='确认验证', exact=True).click()
    expect(demo.locator('.metrics')).to_be_visible()
    demo.set_viewport_size({'width':390,'height':844})
    demo.get_by_role('button', name='展开导航', exact=True).click()
    demo.locator('#main-nav a[data-route="new"]').click()
    expect(demo.locator('#start')).to_be_visible()
    assert demo.locator('#sidebar').evaluate('(node) => node.inert')
    assert demo.evaluate('document.documentElement.scrollWidth <= innerWidth')
    demo.goto(origin + '/?demo=1#/read/10000000-0000-4000-8000-000000000001')
    expect(demo.locator('#manual')).to_be_visible(); capture('mobile','#content')
    assert demo.evaluate('document.documentElement.scrollWidth <= innerWidth')
    demo.set_viewport_size({'width':1100,'height':850})
    demo.goto(origin + '/?demo=1#/tasks')
    demo.get_by_role('button', name='删除', exact=True).first.click()
    expect(demo.get_by_role('dialog')).to_be_visible(); demo.keyboard.press('Escape')
    expect(demo.get_by_role('dialog')).to_have_count(0)
    expect(demo.locator('.job')).to_have_count(4)
    demo.goto(origin + '/?demo=1#/settings')
    demo.get_by_role('button', name='退出登录', exact=True).click()
    expect(demo.get_by_role('heading', name='欢迎回来', exact=True)).to_be_visible()
    demo.get_by_label('邮箱', exact=True).fill('learner@example.com'); demo.get_by_label('密码', exact=True).fill('demo-password')
    demo.get_by_role('button', name='登录', exact=True).click()
    expect(demo.locator('.metrics')).to_be_visible()
    demo.locator('#main-nav a[data-route="settings"]').click()
    demo.get_by_role('button', name='删除账户', exact=True).click()
    dialog=demo.get_by_role('dialog'); expect(dialog.get_by_role('button', name='确认删除账户')).to_be_disabled()
    dialog.get_by_role('textbox').fill('learner@example.com'); dialog.get_by_role('button', name='确认删除账户').click()
    expect(demo.get_by_role('heading', name='欢迎回来', exact=True)).to_be_visible()
    assert demo.evaluate("Object.keys(localStorage).every(key => key.startsWith('vidnote.ui.'))")
    assert not demo_calls, demo_calls
    assert not errors, errors
    demo.close()

    fault = browser.new_page()
    fault_errors=[];fault.on('pageerror',lambda problem:fault_errors.append(str(problem)))
    fault.route('**/api/jobs', lambda route:route.fulfill(status=503,json={'error':{'message':'测试连接故障'}}))
    fault.goto(origin + '/#/tasks')
    expect(fault.get_by_text('暂时无法加载',exact=True)).to_be_visible()
    fault.unroute('**/api/jobs'); fault.get_by_role('button',name='重试',exact=True).click()
    expect(fault.get_by_text('还没有分析记录',exact=True)).to_be_visible()
    fault.route('**/api/jobs', lambda route:route.fulfill(status=401,json={'error':{'message':'测试会话失效'}}))
    fault.get_by_role('button',name='刷新',exact=True).click()
    expect(fault.get_by_text('页面会话已过期',exact=True)).to_be_visible()
    assert not fault_errors,fault_errors
    fault.close()
    return {'real_upload_read_export_cancel_delete':'passed','frontend_pages':'passed','auth_demo':'passed','demo_network_api_calls':demo_calls,'responsive':'passed','fault_recovery':'passed','console_errors':errors,'server_errors':failures,'screenshots':str(output)}


def main():
    url=os.environ['VIDNOTE_TEST_PG_URL'];schema='browser_'+uuid4().hex
    output=Path(os.environ.get('VIDNOTE_BROWSER_ARTIFACT_DIR','data/browser_checks')).resolve();output.mkdir(parents=True,exist_ok=True)
    admin=make_postgres_engine(url,hide_parameters=True)
    with admin.begin() as conn:conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine=make_postgres_engine(url,hide_parameters=True,connect_args={'options':f'-csearch_path={schema}'})
    stop=threading.Event();server=server_thread=worker_thread=None
    try:
        with TemporaryDirectory(prefix='vidnote-browser-') as folder:
            try:
                root,media=Path(folder),Path(folder)/'private';workspace=initialize(engine)
                with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
                origin=f'http://127.0.0.1:{port}'
                app=create_app(engine,media_root=media,workspace_id=workspace,origin=origin,cleanup_interval=.2)
                server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='warning',access_log=False))
                server_thread=threading.Thread(target=server.run,daemon=True);server_thread.start()
                deadline=time.monotonic()+10
                while not server.started and time.monotonic()<deadline:time.sleep(.05)
                assert server.started
                artifacts=UploadArtifacts(engine)
                class LLM:
                    def chat_structured(self,*args,**kwargs):return {'points':[{'category':'B','content':'修改前先备份 <script>window.pwned=1</script>','quote':'先备份再修改'}]},'json_object'
                def extract(job,obj,ctx):
                    assert (media/obj['object_key']).is_file()
                    return {'full_text':'先备份再修改','segments':[{'start':2,'end':4,'text':'先备份再修改'}],'ocr':[]}
                pipeline=UploadPipeline(artifacts,extract,LLM,model='browser-test')
                worker=JobWorker(JobRepository(engine),authorize=artifacts.authorize,pipelines={'upload':pipeline.stages()})
                worker_thread=threading.Thread(target=lambda:worker.run(stop,poll_seconds=.1),daemon=True);worker_thread.start()
                video=root/'学习样本.mp4'
                subprocess.run([find_ffmpeg(load_config()),'-v','error','-f','lavfi','-i','color=size=64x64:rate=1','-t','2','-pix_fmt','yuv420p',str(video)],check=True,timeout=20)
                with sync_playwright() as playwright:
                    browser=playwright.chromium.launch(channel='chrome',headless=True)
                    try:result=check_browser(browser,origin,video,stop,worker_thread,output);print(json.dumps(result,ensure_ascii=False))
                    finally:browser.close()
            finally:
                stop.set()
                if worker_thread:worker_thread.join(timeout=5)
                if server:server.should_exit=True
                if server_thread:server_thread.join(timeout=10)
    finally:
        engine.dispose()
        with admin.begin() as conn:conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()

if __name__=='__main__':
    import sys
    sys.stdout.reconfigure(encoding='utf-8')
    main()
