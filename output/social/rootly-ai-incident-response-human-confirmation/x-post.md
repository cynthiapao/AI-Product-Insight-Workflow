# X thread draft

按顺序连续回复上一条；只复制代码框内的文字。配图和 Alt text 分别上传/填写。字符数为保守预检，发布前以 X 编辑器为准。

## 1/4

```text
1/4
With @rootlyhq:

Rootly's AI Agent doesn't auto-fix incidents. It gathers evidence, matches similar past events, and suggests solutions—but a human confirms before anything changes.

That's the right call for high-stakes incident response.
```

预检长度：244/280

配图：[16:9 总览卡片](rendered/x-card.png)

Alt text: Overview card showing Rootly AI Agent's human-in-the-loop incident response flow

## 2/4

```text
2/4
In the official AI SRE example, the agent calls get_incident, find_related_incidents, and suggest_solutions via MCP.

It surfaces OOMKilled, memory metrics, and deploy commits, then matches INC-4102 and proposes restoring the memory limit in PR #1288.
```

预检长度：255/280

配图：[01-rootly-ai-sre-example.png](../../../inputs/assets/rootly-ai-incident-response-human-confirmation/01-rootly-ai-sre-example.png)

Alt text: Screenshot of Rootly AI SRE example showing tool calls and suggested solution

## 3/4

```text
3/4
The changelog adds a key detail: when multiple changes are needed, the agent asks for approval all at once in a single card.

That reduces friction without removing the human decision point.

It's a practical pattern for AI in high-risk workflows.
```

预检长度：251/280

配图：无需配图

## 4/4

```text
4/4
But the public material leaves gaps.

No data on AI accuracy, false positives, or human override rates. No clear audit trail for approvals.

If the suggestions are often wrong, the agent adds cognitive load instead of reducing it.
```

预检长度：234/280

配图：无需配图

## 官方账号核验

- [ ] Rootly：[@rootlyhq](https://x.com/rootlyhq)（发布前人工核验）
