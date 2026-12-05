# USCIS Tracker

**安装前先确认数据来源。** 要自动查询正式案件状态，需配置另行获批的 USCIS 生产 API。myUSCIS 的两个账户内部接口仅支持手动导入。内部 Event Code 和 Silent Update 的数据来自这些导入。只填收件号会在本机保存案件，接入数据来源后才会收到数据。

原生 macOS App 包含 Overview、Timeline、JSON Explorer、AI Analysis 和 Settings。界面跟随系统浅色或深色外观。菜单栏可打开窗口、立即查询、暂停或恢复。退出应用后，已注册的后台 LaunchAgent 继续运行。

## 安装与验证

1. 从 GitHub 下载 ZIP，解压后双击 **Install.command**。如果 Apple 提示安装 Command Line Tools，批准后等待同一个安装程序继续。
2. 程序将源码克隆到 `~/uscis-tracker`，构建 App、安装到 `/Applications`，注册后台服务并打开 App。没有全局应用目录写权限时使用 `~/Applications`。兼容的 Mac 会自动安装或复用 Ollama 和模型。
3. 在 **Overview** 点 **添加案件…**，输入收件号。添加后页面会显示下一步。没有正式授权 API 时，在案件卡片点 **复制号码并打开 USCIS**，然后在网页粘贴号码查询。要将案件资料存入 App 并生成分析，请点 **导入案件 JSON…**，选择本人取得的案件数据。API、邮件和模型配置位于 **Settings → 显示高级设置**。
4. 支持 macOS 15 或更新版本。Intel 或低于 48 GiB 的 Mac 可使用 Python 规则、历史和本机界面。Qwen MLX 下载仅适用于满足内存条件的 Apple Silicon Mac。首次打开从源码构建的本机签名 App 时，macOS 可能要求确认。

数据放在 `~/Library/Application Support/USCIS Tracker/`。SQLite 存放查询、导入快照、差异、通知和分析，`archive/` 存放原始 JSON 及元数据，`tracker.backup.sqlite3` 支持损坏恢复。升级与卸载后台服务均保留个人档案。

## 数据来源和认证

| 来源 | 自动监控 | 取得的内容 |
| --- | --- | --- |
| myUSCIS 账户详情 `/account/case-service/api/cases/{receiptNumber}` | 仅导入本人已合法取得的案件响应 | 账户提供的事件、时间戳、通知和标志等 |
| myUSCIS 账户状态 `/account/case-service/api/case_status/{receiptNumber}` | 仅导入本人已合法取得的案件响应 | 账户提供的状态、动作代码和管辖字段等 |
| USCIS Torch Case Status API | 生产授权与钥匙串配置完成后 | 授权响应中的正式状态、可用历史及表格类型、收件日期等字段 |
| 公开 Case Status Online | 在浏览器手动查 | 网站提供的案件状态 |
| USCIS 案件邮件 | 配置本机读取专用 Gmail 标签后 | 经筛选、可归类的邮件提示。邮件没有收件号时显示案件未标明 |

在应用工具栏点击 **导入**，可同批选择多份 JSON。默认自动识别来源，必要时可点选详情、状态或正式 API。只提交响应正文。命令行导入可以为本人保存的没有收件号的 JSON 指定已配置案件。用 `--acquired` 提供带时区的原始获取时间。如果缺少原时间，程序以导入时刻记为首次观测。

USCIS 账号登录由浏览器完成。若账号提供 Passkey，可在官方页面设置。已有登录会话及密码管理器由浏览器自行处理。应用不读取浏览器凭据也不发起保活请求。登录后通过本人正常获得的合法途径读取案件并导入。邮件及正式 API 的可用性不会改变账户接口的访问权限。

正式 API 需要通过开发者门户完成沙箱测试、生产审批与凭据配置。官方文档要求至少五个连续日历日的有效沙箱流量和成功、失败响应测试。美国个人经营者可询问资格。把 USCIS 批准信里的端点填入 Settings，把 Client Secret 保存到钥匙串通用密码 `com.chuxuanfu.uscis-tracker.official`，账户使用 Client ID。程序只在内存保存 OAuth Token，并在收到 401 时尝试一次合法的凭据交换。持续 401 或 403 会进入待处理状态。更新凭据后点 **认证后重试**。沙箱命令只使用官方样例收件号，不写入案件档案。

若使用 Gmail，创建专用标签，例如 `USCIS-Tracker`，只将 USCIS 案件通知放入标签。在 Google 允许 App Password 的前提下，把专用 App Password 保存到钥匙串项 `com.chuxuanfu.uscis-tracker.gmail`，账户填 Gmail 地址。在 Settings 填邮箱和标签。读取是只读且不改变已读标记，邮件正文不写入数据库。程序丢弃安全验证码类别，自动邮件需要有效的 Gmail 验证结果。也可用工具栏手动导入 `.eml`，或将已取得的案件通知交给 `mail-inbox/`；只把过滤后的通知摘要写入数据库，文件仍由放入者管理。

- [myUSCIS 条款](https://myaccount.uscis.gov/legal-terms)
- [正式 Case Status API](https://developer.uscis.gov/api/case-status)
- [生产授权](https://developer.uscis.gov/get-started/go-live)
- [开发者 FAQ](https://developer.uscis.gov/faqs)
- [OAuth 凭据](https://developer.uscis.gov/article/how-get-access-tokens-client-credentials)
- [公开状态查询](https://egov.uscis.gov/casestatus/landing.do)
- [Gmail App Password](https://support.google.com/mail/answer/185833)

## 定时运行

`~/Library/LaunchAgents/com.chuxuanfu.uscis-tracker.worker.plist` 安排 00:00、02:00、04:00、06:00、08:00、10:00、12:00、14:00、16:00、18:00、20:00、22:00，在 Pacific Time 时区的 Mac 上与这些时段对齐。后台也按 Pacific Time 记录运行时段和汇总。Mac 变更系统时区后需恢复 Pacific Time 以继续对齐。睡眠错过的运行在唤醒时合并为一次。重启后登录 macOS 用户时恢复。每日 20:00 生成汇总，睡眠错过时在后续运行补发。当日汇总与启动均可去重。

后台与菜单栏查询共享进程锁。网络和限流按来源退避，保留最后成功响应。定时访问只在可用时发起。手动立即查询仍遵守限流退避。**暂停**保留历史并停止计划查询，**立即查询**仍可手动执行。案件查询、AI 分析和登录启动由三个独立作业处理。卸载入口在 Settings，保留案件和分析历史。

在本机 Terminal 中也可运行下面的命令。

```sh
python3 "/Applications/USCIS Tracker.app/Contents/Resources/tracker.py" run
python3 "/Applications/USCIS Tracker.app/Contents/Resources/tracker.py" pause
python3 "/Applications/USCIS Tracker.app/Contents/Resources/tracker.py" resume
python3 "/Applications/USCIS Tracker.app/Contents/Resources/tracker.py" import --source auto ~/Downloads/case-response.json
python3 "/Applications/USCIS Tracker.app/Contents/Resources/setup_tracker.py" status
python3 "/Applications/USCIS Tracker.app/Contents/Resources/setup_tracker.py" uninstall
```

## 本机模型与资源

新版固定使用 `qwen4:35b-a3b-nvfp4`。使用官方 Qwen4 35B-A3B 的约 36 GB NVFP4 MLX 模型；现有 Qwen3.8 模型不删除。Settings 在模型下载后读取实际文件尺寸及可用的量化元数据。本机已有 Ollama 时使用现有程序与模型缓存。自动检查只使用 Python 与本机 Qwen，不消耗 ChatGPT 套餐用量。AI Analysis 另有手动 ChatGPT 复核，使用你正式授权的 ChatGPT 套餐。

安装器默认准备本地模型。若已单独打开 Ollama，可以在 Terminal 手动运行下面的命令。下载成功后退出独立的 Ollama App，让 Tracker 管理本机端口。下载只从官方模型库取得公开权重。

```sh
/bin/zsh Install.command
```

Tracker 启动短寿命、仅监听 `127.0.0.1:11448` 的 Ollama 实例。启用 `OLLAMA_NO_CLOUD=1`，同时最多加载一个模型、接受一个推理任务。端口 11448 专供 Tracker，普通 Ollama 可继续使用 11434。每次请求使用 `keep_alive: 0`，结束后通过 `/api/ps` 检查卸载，并停止 Tracker 启动的服务。默认 16,384 tokens 上下文和 2,048 tokens 输出上限。低功耗精简配置使用 8,192 / 1,200 tokens。高内存压力时自动延后或中止，模型异常退出的自动尝试总数最多三次。夜间静音默认按 Pacific Time 22:00–07:00 推迟自动推理。手动触发仍遵守内存门槛，macOS 低电量时使用精简配置。

每次获取 JSON 后由 Python 验证所用字段的 Schema，保留可识别的未来字段，并完成字段级差异、增删事件、时区换算、Silent Update 与三案的时间关联。AI 获取受上下文限制的相关 JSON 和历史摘录。所有原文与完整差异仍在本机。知识库以 SQLite FTS5 检索已存的 USCIS 文件摘要、字段观察、Event Code 和低置信度社区示例。在 Settings 可导入经本人核对的本地知识库条目。条目记录日期、出处、可信度及适用范围。

本机模型输出按 JSON Schema 约束，并再次验证来源编号。分析界面将模型的事实归纳、可能机制、阶段、后续影响、疑点、行动和不确定性分开显示。从同一页面可查看确定性的字段前后值、历史版本和本次生成的时间、吞吐、tokens、模型与进程内存。官方材料未验证的内部代码保持待证，时间接近只能描述相关性。

- [Ollama 模型标签](https://ollama.com/library/qwen4:35b-a3b-nvfp4)
- [Ollama 0.40.21 发布说明](https://github.com/ollama/ollama/releases/tag/v0.40.21)
- [Ollama Local API](https://docs.ollama.com/api/chat)
- [本机模式与云功能](https://docs.ollama.com/faq)
- [Apple launchd 唤醒行为](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/ScheduledJobs.html)

## 三种分析路径

1. **无变化。** Python 更新 SwiftUI 的摘要、快照和历史。该批次不创建新的推理任务。
2. **有变化。** Python 立即更新界面，并让本机 Qwen 先生成分析。AI Analysis 同时显示本机规则、字段前后值和推理状态。
3. **需要第二意见。** 在已完成的本机报告内点 **用 ChatGPT 复核**。复核窗口首先显示将发送的脱敏数据。首次使用点 **Continue with ChatGPT**，在浏览器授权该应用使用 ChatGPT 套餐。回到窗口再点 **发送脱敏摘要并复核**。云端报告与本机报告分别保存，可在分析版本下拉菜单切换。

手动复核使用官方 Sign in with ChatGPT 与套餐授权，不需要 OpenAI API Key。原始 USCIS JSON、收件号、身份信息、绝对时间和本地报告正文只留在 Mac。本应用发送的内容由固定字段白名单产生，包括表格类型、状态类别、相对时间、代号化的未知代码及公开资料。可在 **Settings → ChatGPT 手动复核** 断开授权。OAuth 凭据位于 macOS 钥匙串。复核请求使用签入用户的套餐额度。是否允许应用在额度耗尽后用 Credits，可在 ChatGPT 的 Usage 设置中控制。

- [Sign in with ChatGPT](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)
- [套餐用量与 Credits 设置](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites)

## M5 Max 性能验收

测试程序使用预先保存的合成案件响应，不查询 USCIS 或读取实际案件。建议先完成一次正常运行。然后关闭 Wi-Fi、以太网及 VPN，用 100 次断网运行同时覆盖持续使用、模型反复卸载和两种应用并行使用。可按实际使用的应用名称修改 `--concurrent-app`。它确认指定应用仍在运行；操作响应由本人在测试期间使用该应用时观察。

```sh
track_resources="/Applications/USCIS Tracker.app/Contents/Resources"
python3 "$track_resources/benchmark_model.py" --output "$HOME/Desktop/USCIS-Tracker-Single.json"

python3 "$track_resources/benchmark_model.py" --iterations 100 --require-offline \
  --concurrent-app "Safari" --output "$HOME/Desktop/USCIS-Tracker-Benchmark.json"
```

每次成功完成会把结果保存到指定文件。文件包含 Ollama 服务器启动时间、模型冷加载、首 token、总耗时、推理吞吐、输入输出 tokens、进程物理 footprint 峰值、Ollama GPU 占用、卸载确认与运行前后系统占用估计。100 次测试按前十次和后十次的卸载后内存中位数衡量增长。系统占用估计包含文件缓存及其他应用，不能当作模型独占 GPU 内存。

合成测试使用本地保存的假数据。模型实际吞吐量、功耗和占用取决于自己的 Mac，运行验收程序后查看结果。
