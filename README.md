# toutiao-publisher

今日头条图文自动化 + 百家号官方 API 发布工具（Python / CLI / MCP）。

> 头条个人号无图文官方 API，用本机 Chrome 操作发布页。  
> 百家号走开放平台 `app_id` + `app_token`。  
> **一篇内容一个文件夹**；头条正式发布后写入时间标记，发百家号前默认校验已满 **72 小时**（首发规则）。

## 安装

```powershell
cd d:\Project\python\toutiao-publisher
pip install -e .
playwright install chrome
```

## 文章文件夹（推荐：长文 + 微头条分目录）

```text
TT-001_选题名/
  长文/
    title.txt              # 主标题
    titles.txt             # 备选标题（发布时默认用 title.txt）
    article.md             # 长文正文；插图 ![说明](images/01.jpg)
                           # 图后可跟居中灰色 <p>…（情景示意）</p> → 写入「图片描述」
    TT-001-封面-….jpg      # 封面（文件名含「封面」即可，不强制 cover.jpg）
    images/
      01.jpg
      02.jpg
    sources.md             # 核验备忘（不上传）
    preview.html           # 本地预览（不上传）
    long_publish.json      # 长文发布后自动生成（链接 + 日期）
    long_publish.txt       # 同上，纯文本便于查看
  微头条/
    微头条正文.txt          # 独立微头条文案（勿勾选长文「同步微头条」）
    01-….jpg               # 微头条配图
    核验与发布备注.txt       # 含发布节奏提醒（不上传）
  publish_status.json      # 根目录时间标记（百家号 72 小时用）
```

也兼容旧的扁平结构（根目录直接放 `article.md` + `cover.jpg`）。

长文插图会逐张上传；封面走「展示封面」。长文命令会强制取消「同步微头条」。

## 发布命令

`--keep-open` **可选**：加上则发完先不关浏览器，方便核对；不加则自动关闭。

发布类命令（`long` / `wtt` / `both`）会 **自动检测登录态**：未登录时弹出 Chrome 引导扫码/账密，你在终端按回车后继续发布，无需先手动 `toutiao login`（仍可单独用该命令只登录）。

正式发布后会先 **等待约 36 秒**（等审核/列表刷新），再抓取长文链接或做微头条评论绑定。

```powershell
# （可选）只登录
toutiao login

# —— 单独发长文 ——
toutiao long draft  .\TT-001_选题名
toutiao long publish -y .\TT-001_选题名
# 成功后写入 长文/long_publish.json（url + published_at）

# 长文已在后台手动发过：补写链接供微头条绑定
toutiao long mark .\TT-001_选题名 --url "https://www.toutiao.com/item/xxxx/"
toutiao long show .\TT-001_选题名

# —— 单独发微头条（读取 long_publish.json，评论区绑定长文）——
toutiao wtt draft   .\TT-001_选题名
toutiao wtt publish -y .\TT-001_选题名
# 不绑定：toutiao wtt publish -y .\TT-001_选题名 --no-bind
# 审核通过后补绑：toutiao wtt bind .\TT-001_选题名

# —— 一键：先长文 → 写链接文件 → 微头条 → 评论区绑定 ——
toutiao both publish -y .\TT-001_选题名
```

旧命令 `toutiao draft` / `toutiao publish` 仍可用，等同于 `long draft` / `long publish`。

## 推荐流程（头条长文 → 微头条 → 满 72 小时百家号）

```powershell
toutiao config init
toutiao login

# 方案 A：分开发
toutiao long publish -y .\我的文章
toutiao wtt publish -y .\我的文章

# 方案 B：一键
toutiao both publish -y .\我的文章

# 满 72 小时后百家号
toutiao wait-status .\我的文章
toutiao bjh publish .\我的文章
```

测试跳过等待（会破坏首发规则，慎用）：

```powershell
toutiao bjh publish .\我的文章 --force
```

## 配置

文件：项目根目录 [`toutiao.config.toml`](toutiao.config.toml)

### 头条相关

| 项 | 含义 |
|----|------|
| `cover_mode` | 默认 `auto`：按文件夹封面数自动（0→无图，1～2→单图，≥3→三图）；也可写死 `单图`/`三图`/`无图` |
| `ad` | 投放广告收益 |
| `toutiao_first` | 头条首发 |
| `sync_weitoutiao` | 是否勾选「同时发布至微头条」。建议 `false`：自动同步质量差，宜长文发完后再单独发微头条导流 |
| `work_claims` | 作品声明多选（文案须与页面一致） |

### 百家号 `[baijiahao]`

| 项 | 含义 |
|----|------|
| `app_id` / `app_token` | 后台「开发 → 基本配置」获取（部分新号可能无此入口） |
| `is_original` | 是否原创 |
| `origin_url_template` | 原文地址模板，可用 `{slug}`（文件夹名）；接口必填且用于去重 |
| `first_publish_wait_hours` | 默认 `72` |

命令写入凭证示例：

```powershell
toutiao config set --bjh-app-id 你的ID --bjh-app-token 你的TOKEN --bjh-wait-hours 72
```

## 时间标记 `publish_status.json`

头条 `publish` / `mark` 成功后写入，例如：

```json
{
  "toutiao": {
    "published_at": "2026-12-02T18:30:00+08:00",
    "mode": "publish",
    "title": "示例标题"
  },
  "baijiahao": {
    "published_at": null,
    "article_id": null
  }
}
```

`toutiao bjh publish` 会读取 `toutiao.published_at`，未满配置小时数则拒绝发布。

## 长文发布记录 `长文/long_publish.json`

```json
{
  "title": "中小学每天一节体育课，两小时运动时间从哪来？",
  "url": "https://www.toutiao.com/item/xxxx/",
  "published_at": "2026-12-03T14:00:00+08:00",
  "mode": "publish"
}
```

微头条发布时读取此文件，在评论区写入引导阅读长文的链接。若发布时仍在审核、绑定失败，可稍后执行 `toutiao wtt bind`。

## 命令一览

| 命令 | 作用 |
|------|------|
| `toutiao login` / `status` | 头条登录 |
| `toutiao long draft/publish` | 单独长文（publish 后等约 36s 再写链接文件） |
| `toutiao long mark --url` | 补写长文链接 |
| `toutiao long show` | 查看 long_publish 记录 |
| `toutiao wtt draft/publish` | 单独微头条（publish 后等约 36s 再评论绑定） |
| `toutiao wtt bind` | 审核通过后补绑长文链接 |
| `toutiao both publish` | 先长文后微头条并绑定 |
| `toutiao draft` / `publish` | [兼容] 等同 long draft/publish |
| `toutiao mark [--url]` | 手动写发布时间；有 `--url` 时同步 long_publish |
| `toutiao wait-status` | 是否满 72 小时 |
| `toutiao bjh publish` | 百家号发布 |
| `toutiao config show/init/set` | 配置 |
| `--keep-open` | 可选，发完不关浏览器 |
## 百家号注意

- 标题长度 **8～40** 字符  
- 正文富文本，接口上限约 2 万字  
- **封面必须是公网 URL**（写在 `cover_urls.txt`）；仅有本地 `cover.jpg` 时可能进草稿  
- `errno=0` 表示受理成功，审核入库是异步的  
- 凭证勿提交公开仓库；`app_token` 泄露请立即重置  

登录态 / 调试图：`.toutiao-data/`（已 gitignore）

## 许可

MIT
