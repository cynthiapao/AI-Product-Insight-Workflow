from __future__ import annotations

import json
import time
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class JsonLLM(Protocol):
    def generate_json(self, system: str, user: str) -> dict[str, Any]: ...


class LLMError(RuntimeError):
    pass


class DeepSeekClient:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str,
        timeout: int = 60,
        retries: int = 2,
    ) -> None:
        if not api_key:
            raise ValueError("DEEPSEEK_API_KEY is required for live runs")
        self.api_key = api_key
        self.url = f"{base_url.rstrip('/')}/chat/completions"
        self.model = model
        self.timeout = timeout
        self.retries = retries

    def generate_json(self, system: str, user: str) -> dict[str, Any]:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system + "\n只返回有效 JSON，不要使用 Markdown 代码块。"},
                {"role": "user", "content": user},
            ],
            "response_format": {"type": "json_object"},
            "thinking": {"type": "disabled"},
            "temperature": 0.2,
            "stream": False,
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                request = Request(
                    self.url,
                    data=body,
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                    },
                )
                with urlopen(request, timeout=self.timeout) as response:
                    result = json.loads(response.read().decode("utf-8"))
                content = result["choices"][0]["message"]["content"]
                return json.loads(content)
            except (HTTPError, URLError, TimeoutError, KeyError, IndexError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt < self.retries:
                    time.sleep(0.8 * (attempt + 1))
        raise LLMError(f"DeepSeek request failed: {last_error}")


class OfflineDemoLLM:
    """Deterministic local substitute used only by the offline demo and tests."""

    def generate_json(self, system: str, user: str) -> dict[str, Any]:
        data = json.loads(user)
        if "[QUALITY_REVIEW]" in system:
            return {"issues": []}
        if "[QUALITY_REVISION]" in system:
            return data["draft"]
        if "[ANGLE]" in system:
            return {
                "reader_problem": "用户需要理解任务执行过程并减少重复操作和等待。",
                "primary_mechanism": "将任务拆成可观察、可交接的步骤，让系统接管重复工作。",
                "task_changes": ["用户原先逐步整理信息；产品汇总过程；用户核对关键结果。"],
                "supporting_mechanisms": ["保留适合任务风险的控制节点"],
                "evidence_urls": [data["evidence"][0]["url"]],
                "author_lens": data.get("author_notes", ""),
                "boundaries": ["离线样例不能验证真实使用效果。"],
            }
        if "[SCOUT]" in system:
            assessments = []
            for index, candidate in enumerate(data["candidates"]):
                dims = {"relevance": 5 if index == 0 else 3, "novelty": 4, "product_depth": 4, "evidence": 4}
                total = round(dims["relevance"] * .35 + dims["novelty"] * .25 + dims["product_depth"] * .25 + dims["evidence"] * .15, 2)
                assessments.append({"candidate_id": candidate["candidate_id"], "application_fit": True, "application_category": "productivity", "score": {**dims, "total": total, "reason": "产品机制清晰，具备近期讨论度和可验证的公开信息。"}})
            return {"assessments": assessments, "selected_ids": [data["candidates"][0]["candidate_id"]]}
        if "[RESEARCH]" in system:
            return {
                "verified_facts": ["该产品把多步骤任务整合进一个可观察的工作流。", "公开页面展示了任务过程和阶段性结果。"],
                "open_questions": ["长期使用中的稳定性仍需真实体验验证。"],
                "quality": "usable",
            }
        if "[CLARIFIER]" in system:
            return {
                "questions": [
                    "哪个具体输出让你第一次觉得模型真正理解了你的设计意图？",
                    "执行顺利和需要多轮调整的分界分别是什么？",
                ]
            }
        if "[COMPARE_ANALYST]" in system:
            names = [item["name"] for item in data["comparison_subjects"]]
            joined = "、".join(names)
            return {
                "one_line": f"在这次真实项目里，{joined} 并不是可以互换的同一种工具，而是在不同阶段承担了不同角色。",
                "core_mechanism": "这次比较不按参数或单次回答排名，而是沿着同一个项目的推进过程观察模型：谁更适合把模糊意图变成方向，谁更适合持续执行，谁更适合精修内容，以及模型之间怎样交接上下文。",
                "why_it_works": "设计探索、代码执行、内容精修和中文表达需要的能力并不相同。把模型放回真实任务阶段，差异才会转化成可以使用的分工，而不是停留在抽象的能力印象上。",
                "limitations": ["这些判断来自一次个人网站项目，不能直接外推到所有任务。", "模型版本和提示方式变化后，体验也可能发生变化。"],
                "personal_judgment": "我更愿意把模型选择理解为工作流设计，而不是寻找一个全能冠军。真正影响效率的，是能否在正确阶段找到合适的协作者，并让前一阶段的意图和约束顺利交给下一阶段。",
                "patterns": [
                    {"name": "按项目阶段分配模型", "principle": "先识别任务处于探索、执行还是精修阶段，再把它交给在该类任务中表现更合适的模型。", "applies_when": "适用于需要多个模型共同完成的中长期创作和产品项目。"},
                    {"name": "建立统一交接上下文", "principle": "用同一份目标、约束、样例和已确认决策作为模型之间的交接材料，减少重复解释和风格漂移。", "applies_when": "适用于频繁切换模型或工具、且需要保持产物一致性的任务。"},
                ],
            }
        if "[ANALYST]" in system:
            name = data["candidate"]["name"]
            return {
                "one_line": f"{name} 把复杂的 AI 执行过程转化为用户可理解、可干预的任务流程。",
                "core_mechanism": "它没有把生成结果作为唯一界面，而是把任务拆成连续阶段，让用户看到系统正在做什么，并在关键节点保留控制权。",
                "why_it_works": "可观察的过程降低了用户面对黑盒系统时的不确定感，也让错误更早暴露，用户可以在最终结果生成前纠偏。",
                "limitations": ["流程透明不等于结果可靠，关键事实仍需核验。", "阶段过多可能给轻量任务增加额外负担。"],
                "personal_judgment": "我更看重它对人机协作节奏的处理，而不是单次回答能力。真正的产品优势来自可理解、可控制的执行过程。",
                "patterns": [{"name": "可观察的 AI 工作流", "principle": "把高耗时或多步骤的模型执行拆成用户能够理解的阶段，并在关键节点提供反馈与纠偏入口。", "applies_when": "适用于等待时间较长、错误成本较高或需要多工具协作的 AI 任务。"}],
            }
        if "[COMPARE_EDITOR]" in system:
            names = [item["name"] for item in data["comparison_subjects"]]
            joined = "、".join(names)
            return {
                "slug": "ai-models-in-one-website-project",
                "title": "同一个网站项目里，不同 AI 模型分别适合做什么？",
                "summary": f"把 {joined} 放进同一次建站过程后，我看到的不是简单的强弱排序，而是它们在探索、执行和精修阶段呈现出的不同角色。",
                "read_minutes": 5,
                "tags": ["AI 产品", "多模型协作", "个人建站"],
                "opening": "大模型并不是可以随意替换的同一种工具。至少在这次个人网站项目里，它们更像几位工作方式不同的协作者，分别在设计探索、持续执行、内容精修和中文表达中发挥作用。",
                "core_experience": f"我把 {joined} 放进了同一个网站项目，而不是用一道标准题测试它们。实际推进中，有的模型更容易接住模糊的设计意图，有的适合在方案确定后持续修改代码，有的更适合处理项目文案。真正明显的差异，不只出现在答案里，也出现在它们怎样追问、怎样延续上下文，以及我需要花多少精力把想法翻译给它们。",
                "why_it_works": "这种分工之所以有意义，是因为建站并不是一个单一任务。最初需要把模糊偏好变成可以讨论的方向，中间需要大量准确而连续的执行，后期还要校准设计细节和中文表达。不同阶段需要的能力不同，把模型放在具体任务里观察，比脱离场景比较参数更接近真实生产力。",
                "boundaries": "这不是一份普遍适用的模型排行榜。体验受到模型版本、上下文长度、提示方式和我对工具熟悉程度的影响，多模型切换还会产生重复交代背景、风格标准不一致和决策丢失等成本。因此，文章中的结论只能代表这次个人网站项目。",
                "personal_judgment": "我的判断是，未来个人使用 AI 的效率差距，未必只来自能否找到最强模型，更来自能否建立一套清楚的协作分工。模型的能力当然重要，但什么时候介入、接收什么材料、完成到什么程度再交给下一个工具，同样属于产品工作流的一部分。",
                "transferable_methods": [
                    {"name": "按阶段而不是按名气选模型", "principle": "先把项目拆成方向探索、方案执行和内容精修，再根据真实表现为每个阶段选择协作者。", "applies_when": "适用于设计、写作、编程混合发生的复杂个人项目。"},
                    {"name": "给模型准备同一份交接单", "principle": "持续维护目标、风格样例、已确认方案和不能改变的约束，让模型切换时共享同一基线。", "applies_when": "适用于需要跨多个模型连续迭代、又不能丢失风格一致性的项目。"},
                ],
            }
        if "[EDITOR]" in system:
            name = data["candidate"]["name"]
            return {
                "slug": "observable-ai-workflow",
                "title": f"我为什么更关注 {name} 的过程，而不只是答案",
                "summary": "一个值得关注的 AI 产品机制：让复杂执行过程可见、可理解，也给用户留下纠偏空间。",
                "read_minutes": 5,
                "tags": ["AI 产品", "交互设计", "工作流"],
                "opening": f"第一次看到 {name} 时，我真正感兴趣的不是它又能多回答一个问题，而是它如何把复杂任务的执行过程交还给用户。",
                "core_experience": "传统对话产品常把任务压缩成输入和答案，中间过程几乎不可见。这个产品选择展示任务阶段、当前动作和阶段性产物。用户不必盯着加载动画猜测系统是否卡住，也能在方向偏离时更早发现问题。",
                "why_it_works": "这种设计缓解了 AI 产品最常见的不确定性。过程可见会建立适度信任，阶段性结果又提供了判断线索。它并没有承诺模型不会犯错，而是让错误变得更容易被看见和修正。对用户来说，等待不再只是被动消耗，而是一个可以理解任务进度、判断方向是否正确的过程。",
                "boundaries": "透明流程也可能变成表演式进度。如果阶段信息与真实执行无关，反而会消耗信任；对于低风险、几秒即可完成的任务，复杂流程也没有必要。",
                "personal_judgment": "我认为这类产品的竞争点正在从模型回答能力转向任务组织能力。真正有价值的不是展示更多思考文本，而是让用户知道下一步发生什么、何时需要介入，以及结果依据来自哪里。如果这些过程信息能够对应真实动作，它会比单纯提高回答速度更能建立长期信任，也更适合进入高风险的业务流程。",
                "transferable_methods": [{"name": "可观察的 AI 工作流", "principle": "将长耗时、多步骤的 AI 任务拆成真实且可验证的阶段，并在关键节点提供纠偏入口。", "applies_when": "适用于企业分析、深度研究、数据处理等错误成本较高的任务。"}],
            }
        if "[SOCIAL]" in system:
            article = data["article"]
            requirements = data.get("platform_requirements", {})
            x_format = requirements.get("x_format", "thread")
            content_track = requirements.get("content_track", "deep_insight")
            lead_text = "AI can generate a polished result fast.\n\nUnderstanding what the user means is a different product challenge."
            thread = [
                {"text": lead_text, "image_kind": "cover", "alt_text": "An overview of generation speed and intent alignment."},
                {"text": "A real screenshot gives us something concrete to discuss.\n\nThe question is which design choices need clarification before another revision.", "image_kind": "screenshot", "screenshot_id": "primary-result", "alt_text": "The product result discussed in the article."},
                {"text": "A better workflow helps define the task before executing it.\n\nWhere do you spend more time: expressing the idea, generating a draft, or refining the result?", "image_kind": "none"}
            ] if x_format == "thread" else []
            return {
                "social_standard": "v5",
                "content_track": content_track,
                "article_slug": article["slug"],
                "key_takeaway": "AI 可以快速生成结果，但优秀的产品还需要降低用户把模糊感受转化为明确要求的成本。",
                "x_post": {
                    "format": x_format,
                    "text": lead_text if x_format == "thread" else "AI can generate a polished result fast.\n\nThe harder product problem is understanding what a user means before the prompt becomes precise. Speed removes execution time; it does not remove the work of translating intent.",
                    "headline": "Generation is fast. Understanding is harder.",
                    "thread": thread,
                    "image_recommended": True,
                    "image_brief": "Use one real product or project screenshot with a restrained annotation that supports the core insight.",
                    "alt_text": "A real screenshot showing the product experience discussed in the article.",
                    "mentions_applicable": False,
                    "official_mentions": [],
                    "unresolved_product_mentions": [],
                },
                "xiaohongshu": {
                    "title": "AI省下了哪一步？",
                    "body": "这次真正把 AI 放进项目流程以后，我发现它最明显的价值是缩短执行时间，但它没有自动消除表达和判断的成本。\n\n当目标足够明确时，生成可以很快；当我只有一种模糊感受时，仍然需要把它拆成模型能够执行的要求。对我来说，这也是判断一个 AI 产品是否好用的重要分界：它只是等待完整指令，还是能帮助用户一起定义问题。\n\n如果让你选择，你更希望 AI 帮你加快生成，还是先帮你把模糊想法说清楚？",
                    "hashtags": ["AI产品", "产品经理", "工作流"],
                },
                "carousel": [
                    {"order": 1, "kind": "cover", "title": "AI 真正省下了哪一步？", "body": "一次真实项目复盘", "screenshot_id": None},
                    {"order": 2, "kind": "screenshot", "title": "先看真实结果", "body": "这张图用于交代项目背景，而不是装饰。", "screenshot_id": "primary-result"},
                    {"order": 3, "kind": "insight", "title": "生成很快，理解更难", "body": "模糊感受仍需要被翻译成可以执行的要求。", "screenshot_id": None},
                    {"order": 4, "kind": "insight", "title": "表达成本仍然存在", "body": "模糊感受还需要被拆成色彩、排版、间距和交互。", "screenshot_id": None},
                    {"order": 5, "kind": "insight", "title": "产品应该参与定义任务", "body": "让用户先看见可选择的方向，再把确定的要求交给生成环节。", "screenshot_id": None},
                    {"order": 6, "kind": "closing", "title": "产品启示", "body": "优秀的 AI 产品不仅执行任务，也帮助用户定义任务。", "screenshot_id": None},
                ],
                "screenshots": [
                    {
                        "screenshot_id": "primary-result",
                        "filename": "01-primary-result.png",
                        "required": True,
                        "source_kind": "product",
                        "purpose": "展示文章所讨论产品或项目的真实最终效果。",
                        "capture": "截取最能对应文章核心体验的完整界面，保留必要上下文并隐藏个人敏感信息。",
                        "annotation": "真实项目中的结果",
                        "used_for": ["x", "xiaohongshu"],
                    }
                ],
            }
        raise LLMError("Unknown offline demo prompt")
