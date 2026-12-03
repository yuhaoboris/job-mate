# job-mate · 职伴

在 BOSS 直聘、智联招聘、前程无忧和猎聘筛选岗位、投递简历和查看求职进展。

```sh
npx skills add yuhaoboris/job-mate --skill job-mate
```

> 帮我找杭州的 AI 全栈岗位，按职位写招呼语，再看看有没有 HR 要回复。

> 用智联招聘找东莞的全栈岗位，给合适的招聘者打招呼，并投递我在智联的简历。

> 用前程无忧筛选广州的全栈岗位，把我现有的在线简历投给合适的岗位。

BOSS 直聘、智联招聘和猎聘支持在网页打招呼及跟进会话。前程无忧网页提供筛选、直接投递和投递进度，招聘者沟通转到手机。搜索只需职位和城市，投递需要本轮明确授权。每轮汇报实际联系和投递结果，面试时间由你决定。

需要 Python 3.9+、能读写本地文件的 Agent，以及[浏览器工具](references/browser.md#浏览器选择)。登录与验证码由本人处理。使用前请了解[数据隐私与安全边界](SECURITY.md)。

若已安装 Hermes Agent，可通过 `default` 已配置的渠道（如飞书）同步接收报告，详见[交付渠道](references/report.md#交付渠道)。

离线安装：运行 `python3 scripts/build.py --out /path/to/export`，复制导出的 `job-mate/`。

[求职流程](SKILL.md) · [数据命令](references/protocol.md) · [贡献](CONTRIBUTING.md) · [安全](SECURITY.md) · [Apache-2.0](LICENSE)
