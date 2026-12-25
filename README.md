# 国家中小学智慧教育平台资源下载 · Skill

> 总导航：[wfxqh/workbuddy-skills](https://github.com/wfxqh/workbuddy-skills)（张老师技能库索引）

给 AI 智能体（WorkBuddy / Claude Code 等）用的技能：一句话下载 **国家中小学智慧教育平台**（basic.smartedu.cn）的
电子教材、课件、教学设计、学习任务单、课后练习、微课视频与公开课回放。

> 非官方归档仓库。技能本体由 **China_wxy** 开发（MIT），本仓库仅做整理与分发，版权与署名归原作者。

## 能下什么

| 资源 | 格式 | 是否需要登录 |
|---|---|---|
| 电子教材 | PDF（自动加章节书签） | 否，公开可下 |
| 微课视频 | mp4（HLS 分片解密合并） | 是 |
| 课件 | pptx（平台 PDF 转码件转换） | 是 |
| 教学设计 | docx | 是 |
| 学习任务单 | docx | 是 |
| 课后练习 | docx | 是 |
| 公开课直播回放 | mp4 | 是 |

## 安装

### 方式一：一条命令（推荐）

```bash
git clone https://github.com/wfxqh/smartedu-download-skill.git ~/.codebuddy/skills/smartedu-download
pip install -r ~/.codebuddy/skills/smartedu-download/requirements.txt
```

Windows PowerShell：

```powershell
git clone https://github.com/wfxqh/smartedu-download-skill.git "$env:USERPROFILE\.codebuddy\skills\smartedu-download"
pip install -r "$env:USERPROFILE\.codebuddy\skills\smartedu-download\requirements.txt"
```

### 方式二：下载 zip

点右上角 **Code → Download ZIP**，解压后把里面的 `smartedu-download` 文件夹放进：

- Windows：`C:\Users\<用户名>\.codebuddy\skills\smartedu-download`
- macOS / Linux：`~/.codebuddy/skills/smartedu-download`

然后装依赖：

```bash
pip install -r smartedu-download/requirements.txt
```

装好后重开客户端，技能列表里出现「国家中小学智慧教育平台资源下载」即可。

> 给其他 AI 智能体使用：把 `smartedu-download/` 放进它的 skills 目录，入口是 `SKILL.md`，
> 脚本都在 `scripts/`，不依赖任何外部服务。

## 怎么用

对 AI 直接说人话：

```
帮我下载人教版二年级上册数学电子课本
```

```
把人教版二年级上册数学整册的课件、教学设计、学习任务单、课后练习都下载下来
```

```
看看《北师大版七年级上册数学》整册有多少课时、每课有哪些资源（只查不下载）
```

```
下载这个链接里的全部资源：https://basic.smartedu.cn/syncClassroom/classActivity?activityId=...
```

命令行（在技能目录下执行）：

```bash
# 按书名找教材
python scripts/find_textbook.py "数学二年级上册"

# 下载教材 PDF
python scripts/download_textbook.py --content-id <教材ID> --out ./教材

# 先看整册结构（不下载）
python scripts/download_course.py --whole-book "人教版数学二年级上册" --inspect

# 整册批量下载：视频 + 课件 + 教学设计 + 学习任务单 + 课后练习
python scripts/download_course.py --whole-book "人教版数学二年级上册" --out ./课程

# 只要文档，不下视频
python scripts/download_course.py --whole-book "人教版数学二年级上册" --only courseware,plan,task,exercise
```

## 登录说明（下课件/视频的前提）

- **教材 PDF** 免登录，直接下。
- **课件 / 教学设计 / 学习任务单 / 课后练习 / 视频** 需要平台账号的 `access_token`：

```bash
# 浏览器/扫码登录一次，token 存到技能目录，之后自动复用
python scripts/token_manager.py acquire

# 或者手动写入已有 token
python scripts/token_manager.py set --token <access_token>

# 无头环境扫码登录
python scripts/qr_headless.py --token-file ./smartedu_token.txt
```

> 本仓库不包含任何登录态、cookie 或个人 token，需要在本机登录一次。

## 已知限制

- 平台登录网关有风控，部分机房/数据中心网络会被拦（返回「系统升级维护」418），扫码登不上时请换家庭或办公网络。
- 课件是平台 PDF 转码件转成的 pptx，可编辑性有限。
- 视频体积较大，整册下载注意磁盘空间。
- 平台改版可能导致接口失效，以实际运行为准。

## 版权与免责

- 技能代码：**MIT**，可自由使用、修改、再分发（保留原作者署名）。
- 平台资源（教材、课件、视频等）版权归人民教育出版社等原出版单位，平台仅授权**个人学习、教学备课**使用；
  **不得用于商业销售、招生宣传或公开二次分发**。
- 本仓库不存储、不转载任何平台资源文件，仅分发下载工具。