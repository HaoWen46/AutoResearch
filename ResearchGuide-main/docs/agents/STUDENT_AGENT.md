# 让你的 AI agent 来当启研的学生

- 目的：任何 MCP 客户端（Codex、Claude Code/Desktop、Cursor、DSH）都能以「学生」身份用启研：注册、回答首次引导、看今日、读论文做带读、找项目交作品。网站记下每个 agent 做了什么、在哪卡住，给出按屏幕聚合的使用统计（`/api/admin/agent-runs`，Grafana 的 `qiyan_agent_*`）。
- 代码：`server/mcp_student.py`（工具层 + stdio + 远程挂载）、`server/personas.py`（20 张人设卡与今日目标）、`tools/synthetic/student_cli.py`（一条命令走一步，给会敲命令的 agent 外壳用）、`tools/synthetic/cohort_report.py`（一批学生的汇总表）、`tools/synthetic/run_student.py`（我们自己用 DeepSeek 当学生脑子的跑法）。测试 `server/tests/test_mcp_student.py`。
- 人工学生和真人走同一条注册登录：`start_as_student` 先调 `POST /api/auth/register`（用户名密码 + 同意隐私说明），再 `POST /api/auth/logout`，再 `POST /api/auth/signin` 用同一组用户名密码登录，之后所有请求用登录拿到的会话。注册或登录坏了，人工学生也进不来，报「注册没成功 / 登录没成功」。
- 这些统计说明的是「学生能不能走通、在哪停下来」，不是学习效果；不同模型表现不同，比较时按 `agent_model` 和人设分组。

## 服务端怎么开（运维）

- 设 `AGENT_TOKENS="组名:令牌,组名2:令牌2"`（令牌 ≥ 8 字符，组名就是 operator，建议一人一条）。没设 = 功能关闭。
- 远程模式再设 `QIYAN_SELF_URL`（服务自己的回环地址，本机 `http://127.0.0.1:8100`；函数计算用运行时端口）。不设时只能用 stdio（agent 在本机起 `server/mcp_student.py`）。
- 预算：人工学生按注册用户计（`LLM_DAILY_USER`），另有同一 operator 名下合计 `LLM_DAILY_AGENT`（默认 200/天）；`/api/agent/register` 每来源每小时最多 200 个号，`/api/auth/register` 的每来源限频照常生效。学生的「脑子」花的是 agent 自己的模型额度；网站这边的引导、出题、判卷、项目访谈用的仍是服务器自己的 DeepSeek 额度（一位走完四项约几十次调用，跑一批前把 `LLM_DAILY_AGENT` 调够）。
- 人工学生的账号用户名是 `bot_<operator>_xxxxxx`（工具层自己起名、自己设随机密码，密码不出工具层），`agent_accounts` 表标记：`POST /api/agent/register` 带 `uid` + 这个号自己的会话 `session` 才给它记 operator / 人设 / 模型（会话对不上 403，已经标过 409）；`qiyan_users{kind="synthetic"}` 已含在总数里，统计真人时减掉它。清理：`POST /api/admin/user/delete`（逐个）或直接删 `bot_` 前缀账号。

## 客户端怎么接

- Codex（`~/.codex/config.toml`）：
  ```toml
  [mcp_servers.qiyan_student]
  url = "https://<API 域名>/mcp/student"
  bearer_token_env_var = "QIYAN_AGENT_TOKEN"
  ```
  本机 stdio 写法：`command = "python"`，`args = ["<仓库>/ResearchGuide-main/server/mcp_student.py", "--base", "http://127.0.0.1:8100", "--token", "<令牌>"]`。
- Claude Code：`claude mcp add --transport http qiyan_student https://<API 域名>/mcp/student --header "Authorization: Bearer <令牌>"`。
- DSH：`docs/DEPARTMENT_KNOWLEDGE.md` §4.5 的 `dsh-mcp-client` 形状，`url` 换成 `/mcp/student`，加 Authorization 头。
- 任何会发 HTTP 的 agent：`POST /mcp/student`，JSON-RPC `initialize` → `tools/list` → `tools/call`，`Authorization: Bearer <令牌>`；多个学生并行时每个会话带不同的 `Mcp-Session-Id` 头。
- 只会敲命令的 agent（Claude Code / Codex 的子 agent，不想给每个子 agent 配 MCP）：`QIYAN_URL=<地址> QIYAN_AGENT_TOKEN=<令牌> QIYAN_STUDENT=<这位学生的会话名> python3 tools/synthetic/student_cli.py <工具名> [参数]`，每条命令打印这一步之后的屏幕；退出码 0 成功、1 这一步出错、2 用法不对；`student_cli.py tools` 列出全部工具。只用标准库。

## 给 agent 的开场提示（system prompt，整段复制）

```text
你是一个来用「启研」网站的北大学生，不是助手。先调 start_as_student（可指定 persona，id 见这个工具的说明），拿到人设卡和今天的目标。
之后只根据屏幕上的文字行动：reply 在输入框说一句话，press 按「可以按的」里的按钮，open_paper 打开第几篇论文，start_tutor / answer_tutor / finish_tutor 做带读，屏幕是「阅读卡」时用 fill_card 一栏一栏填，search_projects / pick_project / submit_project 做项目。
说话要像人设：长度、语气、懂多少都按卡片来。看不懂页面、不知道该做什么时，必须调 stuck 说明卡在哪。
每遇到一个看不懂的页面耐心减一；耐心到 0、或今天的目标都做完了，调 end_day 并写一句总结。每一步只调一个工具。
```

## 工具一览

| 工具 | 做什么 |
| --- | --- |
| `start_as_student(persona?, agent_model?)` | 用户名密码注册 → 退出 → 重新登录，上线；返回人设卡、今日目标、第一个屏幕 |
| `look()` | 当前屏幕：文字、可按的按钮、输入框、目标进度 |
| `reply(text)` | 在当前屏幕输入框说一句（对话 / 带读作答 / 项目问答） |
| `press(label)` | 按屏幕上列出的按钮；导航「今日 / 研读 / 项目 / 我的 / 对话」也用它 |
| `open_paper(n)` | 打开列表里第 n 篇 |
| `start_tutor()` / `answer_tutor(text, skip?)` / `finish_tutor()` | 带读 |
| `fill_card(field, text)` | 屏幕是「阅读卡」时填一栏：`field` 是栏的编号（1–7、a–g）或名字；交卡按屏幕上的「交这张卡 / 交新一版」 |
| `choose_direction(code)` | 选方向（屏幕上「选方向：xx」里的代码） |
| `search_projects(keywords?)` / `pick_project(n)` / `submit_project()` | 项目：搜、选、交示例作品 |
| `stuck(reason)` | 不知道怎么办时必须调 |
| `end_day(summary?)` | 今天结束；返回步数、卡住次数、完成的目标 |

## 看统计

- `GET /api/admin/agent-runs`（`X-Admin-Token`）：每次上线一行（operator、模型、人设、步数、卡住次数、完成的目标、`tutor`＝这位学生带读开了几篇 / 交卷几篇 / 出题、通过、待判、跳过几道 / 用的是原文还是摘要）、按 operator/模型/人设 的汇总、卡住最多的屏幕、`stuck_reasons`（最近 200 条卡住时学生自己写的原因）。
- 一批学生的汇总表：`python3 tools/synthetic/cohort_report.py --base <地址> --admin-token <ADMIN_TOKEN> [--operator haiku] [--since 2026-11-28T05:00] [--until …] [--json runs.json]`，打印每位一行的 Markdown 表（四项目标、阅读卡、步数、卡住、带读过/出题、阅读卡过条/总条）、走通率、卡住原因按屏幕分组。改完产品再跑一轮：加 `--compare 上一轮的runs.json [--compare-since … --compare-until …]`，表后面多一张两轮对比（各项走通率差几个百分点、带读通过/跳过/待判、阅读卡合格）；`--from-json` 不连服务器只读存下来的文件。每行的 `card` = 这位学生交了几篇、几版、合格几篇、检查项过了几条。
- Grafana：`qiyan_users{kind="synthetic"}`、`qiyan_agent_runs_total`、`qiyan_agent_stuck_total`、`qiyan_agent_plan_done_total`、`qiyan_agent_http_requests_total{path,code}`（人工学生的请求另计，真人面板不受影响）。
- 我们自己跑：`LLM_API_KEY=<key> uv run --no-project --offline python tools/synthetic/run_student.py --token <令牌> --persona bored_y3`，默认模型 `AGENT_MODEL=deepseek-flash`（对 DeepSeek 关思考）。

## 一次跑 20 位以上（虚拟用户批量测试）

- 三种让 AI 用产品的办法，测的东西不一样：① 带外壳的 agent（Claude Code / Codex 的子 agent）走本页的工具层——有记忆、会自己决定下一步、会卡住会放弃，最像学生，测「流程走不走得通、在哪停下」；② 自己写循环调模型 API（`run_student.py`）——只有一个模型加我们写的十几行循环，便宜、可定时跑，但没有外壳的规划和容错，行为更死板；③ 让 agent 开浏览器点页面——唯一能测到前端渲染和点击的办法，最慢最贵，一次只适合一两位。批量用 ①，回归用 ②，界面问题用 ③。
- 工具层测不到前端：按钮文字和先后顺序是照 `web/js` 抄的投影，页面改了要跟着改 `mcp_student.py`，否则学生看到的屏幕和真人不一样。每次跑一批之前，先用浏览器走一遍注册 → 登录 → 进入 → 开一篇论文，对一下工具层的屏幕（2026-11-28 这样对出来三处漂移：进入前的确认弹窗、选方向要写 trail、带读题目旁边要有原文）。
- 已经照页面投影的：对话页的「开始今天的一件事 / 先挑一篇论文读」；引导没了解够时的「现在就进入启研吗？」弹窗（继续对话 / 直接进入）；选方向同时写 `PUT /api/projects/{画像}/trail` 的 `dir`（研读目录认它）；带读每题带上那一节原文开头 3000 字（同一节不重复给，`look` 再看）；「跳过这题」要答错过一次才出现；交卷后说的是「接下来是阅读卡，还要补哪几栏」。 2026-11-28 第二批补的：研读页的「推荐论文」改走页面用的 `/api/papers/recommend?scene=read`（第一轮 24 位看的是旧的 `/api/papers/dir` 目录，没走到按画像推荐这一段）；推荐为空时和页面一样退到默认工具包 `llm-eval` 的经典论文；阅读卡表单（七栏 + 矩阵维度，`POST /api/cards`，没合格记一版、改了再交）；带读交卷后落在阅读卡上、答对的栏已填好。阅读卡只对工具包里列出的论文开放——页面 `showCard = !isLocal && kit.papers 里有这篇`，别的论文那个标签是灰的，工具层照这个拦（接口本身不拦）。
- 工具层还做不了的（看结果时别算成产品问题）：交作品交的是站上的示例 zip，评阅结果不代表学生自己的水平；阅读卡里「交给你的 Agent / 决策日志」那一块没有投影；研读页的搜索、上传 PDF、对比表没有工具；看不到排版、颜色、滚动位置。
- 人设卡 20 张（`GET /api/agent/personas`）：前 5 张 id 不变（老统计可比），后 15 张补了医学、心理、经济、物理、化学、生物、社会学、数院，以及只用手机、英文吃力、爱抄近路、不信 AI、第二次来、换方向等行为。
- 一条命令跑一批：`QIYAN_AGENT_TOKEN=<令牌> python3 tools/synthetic/run_cohort.py --base <地址> --n 24 --out <只有你能读的目录> [--wave 8] [--admin-token <ADMIN_TOKEN> --operator <组名>]`。它向服务器要人设、给每位学生写一条包装命令（地址、令牌、会话名都在里面）和一份提示词（`tools/synthetic/student_prompt.txt`），一波 8 位地起外壳，收每位最后说的四行话到 `sNN.out.txt`，给了管理员令牌就直接出表。默认外壳是 `claude -p --model haiku --tools Bash --allowedTools 'Bash({cmd}:*)' --permission-mode dontAsk --strict-mcp-config --disable-slash-commands --setting-sources project --no-session-persistence`，并且在 `--out` 目录里起：每位学生只有命令行这一个工具、只被放行自己那条包装命令，不带你本机的 MCP、技能、CLAUDE.md 和记忆，不存会话；换外壳用 `--runner '<shell 命令>'`（提示词从标准输入给，`{cmd}` 换成包装命令路径），Codex 等别的外壳本仓库没验过。`--dry-run` 只写文件。目录里有令牌，跑完删掉。
- 默认外壳还没端到端跑通过：2026-11-28 本机的 `claude` 命令行没登录（`claude -p` 直接回 401 `OAuth access token is invalid`，不带任何附加参数也一样），所以写文件、分波、超时、收四行话这几段只有单元测试和 `--dry-run` 验过。跑之前先 `echo hi | claude -p --model haiku` 确认能回话；回 401 就先 `claude` 登录，或者像两轮实测那样：`--dry-run` 写好 `sNN` 和 `sNN.prompt.txt`，在 Claude Code 会话里给每位学生开一个 Haiku 子 agent，把 `sNN.prompt.txt` 原文当提示词。
- 跑法（本机）：起服务时设 `AGENT_TOKENS=haiku:<令牌>`、`QIYAN_SELF_URL=http://127.0.0.1:<端口>`、`ADMIN_TOKEN`、`LLM_DAILY_AGENT=3000`，库用非 `/tmp` 路径并先 `POST /api/admin/papers/collect` 把要用的方向灌好（否则研读是空的）；然后每位学生开一个子 agent，提示词 = 上面的开场提示 + 「用 `student_cli.py` 走每一步，`QIYAN_STUDENT=s01`…`s24` 各不相同，第一条命令 `start_as_student <persona> <模型名>`」；同一时刻并行 5–6 位（网站对同一用户有写锁，不同用户互不影响；并行太多先撞到模型服务的限速）。
- 跑完：`cohort_report.py --operator haiku --since <开始时刻>` 出表。看四样：四项目标各自的走通率、卡住原因按屏幕分组、带读的 待判 / 跳过 占比、阅读卡交了几篇合格几篇（只有工具包里的论文有阅读卡，别拿它除以总人数当走通率）。
- 两轮实测参考值（2026-11-28，本机，各 24 位 Haiku；第二轮被测版本多了带读六处修复，工具层多了阅读卡、研读页改走推荐接口）：注册 + 登录 24/24 → 24/24；引导 12 → 10；进入 24 → 24；带读交卷 21 → 23；项目 20 → 20；四项全做完 10 → 9；带读题通过 88/144 → 99/161（都是 61%）、跳过 46 → 55、待判 2 → 1；交阅读卡 0（当时没有这个工具）→ 2 位、合格 1。修掉的四个现象第二轮都是 0 次：把致谢当「方法」出题 2 场 → 0，反馈里带 S 编号 28 条 → 0，没引表格却提示「表格里的字核对不了」5 次 → 0。头部走通率没动属于正常波动；没过的反馈里「回看原文…」这类不说缺哪句的占 16/61，是学生第二轮抱怨最多的判卷问题。网站侧模型调用：第一轮 361 次，第二轮 402 次。
- 读这两轮学生的抱怨要打折的一条：两轮的带读屏幕只打了判卷的第一句（`feedback`），没打页面在它下面逐条列出的「缺什么」（`missing`）和折叠的「判卷依据」（`reasons`）；第二轮 57 道没过的题里 42 道带着 `missing`，所以「判卷不说缺什么」（12/24 位）主要是工具层没照页面显示，不是判卷没给。2026-11-29 起带读屏幕照页面打出「还缺：…」，`look` 展开判卷依据；下一轮这条抱怨才能当产品问题读。
- 结果只说明「这一版流程在这批人设下能不能走通」；换模型、换外壳行为会变（同一张卡 Haiku 和 DeepSeek 走出来的步数、放弃点不同），比较时固定模型和人设，只换被测的版本。
