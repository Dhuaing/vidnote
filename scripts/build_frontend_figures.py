"""Render code-native report diagrams and structural wireframes with local Chrome."""
from pathlib import Path
from html import escape

from playwright.sync_api import sync_playwright

OUTPUT = Path(__file__).resolve().parents[1] / 'docs' / '前端设计' / 'figures'


def svg_start(title, height=400):
    return [f'<svg xmlns="http://www.w3.org/2000/svg" width="720" height="{height}" viewBox="0 0 720 {height}">',
            '<rect width="100%" height="100%" fill="white"/>',
            '<style>text{font-family:"Microsoft YaHei",sans-serif;fill:#233c2d;font-size:18px}.small{font-size:15px}.title{font-size:23px;font-weight:600}.line{stroke:#7d9787;fill:#f5f8f5;stroke-width:1.5}</style>',
            f'<text x="28" y="38" class="title">{escape(title)}</text>']


def box(parts, x, y, width, height, lines, *, dashed=False):
    parts.append(f'<rect class="line" x="{x}" y="{y}" width="{width}" height="{height}" rx="5" {"stroke-dasharray=\"7 5\"" if dashed else ""}/>')
    top = y + height / 2 - (len(lines)-1)*14
    for index, text in enumerate(lines):
        parts.append(f'<text x="{x+width/2}" y="{top+index*28+6}" text-anchor="middle">{escape(text)}</text>')


def prototype(name, title):
    parts=svg_start('结构原型：'+title)
    if name in ('login','register','forgot'):
        box(parts,28,70,260,298,['VidNote','从经验中学习','回到原文核对'])
        fields={'login':['邮箱','密码','登录'],'register':['邀请码 / 邮箱','密码 / 确认密码','创建账户'],'forgot':['邮箱','申请恢复','设置新密码']}[name]
        for index, label in enumerate(fields):box(parts,335,92+index*76,330,54,[label])
        parts.append('<text x="500" y="350" class="small" text-anchor="middle">字段校验 / 提交中 / 错误与成功反馈</text>')
    else:
        box(parts,28,70,140,298,['VidNote','工作台','新建分析','分析任务','知识库','设置'])
        if name=='overview':
            for index,label in enumerate(['笔记完成','正在处理','最近分析']):box(parts,192+index*164,70,148,64,[label])
            box(parts,192,152,476,64,['上传视频，开始学习'])
            box(parts,192,234,476,134,['最近任务与状态','继续阅读入口'])
        elif name=='new':
            box(parts,192,70,476,170,['拖入或选择一个 MP4 / MOV','文件名与大小提示'],dashed=True)
            box(parts,192,256,476,48,['上传进度 / 停止上传'])
            box(parts,192,320,476,48,['模型服务与数据发送说明'])
        elif name=='tasks':
            box(parts,192,70,476,48,['搜索 / 状态筛选 / 刷新'])
            for index in range(3):box(parts,192,134+index*80,476,64,['任务标题与时间','阶段状态 / 阅读 / 取消 / 删除'])
        elif name=='library':
            box(parts,192,70,476,48,['搜索已完成的知识笔记'])
            for index in range(2):box(parts,192,136+index*122,476,102,['私有学习笔记','标题 / 时间 / 阅读入口'])
        else:
            box(parts,192,70,476,48,['标题 / 复制 / 导出 / 原文依据'])
            box(parts,192,136,110,232,['目录','章节锚点'])
            box(parts,316,136,220,232,['笔记正文','安全 Markdown','阅读字号'])
            box(parts,550,136,118,232,['原文','视频标签','可靠时间点'])
    parts.append('</svg>');return ''.join(parts)


def diagrams():
    parts=svg_start('VidNote 网站结构与分析流程',440)
    box(parts,245,70,230,48,['个人学习空间'])
    box(parts,28,154,206,76,['材料入口','上传 / 任务状态'])
    box(parts,257,154,206,76,['知识阅读','知识库 / 原文来源'])
    box(parts,486,154,206,76,['空间管理','账号 / 额度 / 设置'])
    parts.append('<path d="M360 118v18H131v18 M360 136v18 M360 136h229v18" stroke="#7d9787" fill="none" stroke-width="2"/>')
    for index,label in enumerate(['提交材料','提取内容','整理知识','阅读与核对']):
        box(parts,28+index*176,280,154,54,[label])
        if index<3:parts.append(f'<path d="M{182+index*176} 307h22" stroke="#7d9787" stroke-width="2"/>')
    parts.extend(['<text x="28" y="379" class="small">真实接口：上传、进度、结果、取消与删除。</text>',
                  '<text x="28" y="408" class="small">账号、邮箱和额度：当前仅在独立演示适配器中验证。</text>','</svg>'])
    result={'structure':''.join(parts)}
    parts=svg_start('提示词与实现约束（文字示意，不是对话截图）',440)
    box(parts,28,70,664,86,['用户任务：按照前端设计先完成文档和实现功能'])
    for index,label in enumerate(['不预设行业或学习目标，按视频内容整理','真实 API 与演示数据分离，状态和费用不虚构','安全渲染原文与模型输出，不在浏览器保存密钥','覆盖加载、错误、恢复、移动宽度和键盘操作']):
        parts.append(f'<text x="48" y="{204+index*48}">{index+1}. {label}</text>')
    parts.append('</svg>');result['prompt']=''.join(parts)
    for name,title in [('overview','学习工作台'),('new','新建分析'),('tasks','分析任务'),('library','知识库'),('reader','学习阅读器'),('login','登录'),('register','邀请注册'),('forgot','密码恢复')]:result['prototype-'+name]=prototype(name,title)
    return result


def main():
    OUTPUT.mkdir(parents=True,exist_ok=True)
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(channel='chrome',headless=True)
        try:
            page=browser.new_page(viewport={'width':720,'height':440},device_scale_factor=2)
            for name,svg in diagrams().items():
                (OUTPUT/f'{name}.svg').write_text(svg,'utf-8')
                page.set_content('<html><body style="margin:0">'+svg+'</body></html>')
                page.locator('svg').screenshot(path=str(OUTPUT/f'{name}.png'))
        finally:browser.close()
    print('Report structure diagrams and wireframes rendered.')


if __name__=='__main__':main()
