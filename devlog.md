#  Development log （开发日志）

> 项目：RPF-Agent（招投标 AI 智能评标系统）
> 本文档面向开发者，记录**现状快照、踩坑档案、技术债与路线图**，与 [README.md](README.md)（使用说明）互补；架构细节见 [docs/architecture.md](docs/architecture.md)，重大决策见 [docs/decisions/](docs/decisions/)。
> 更新惯例：每个开发周期（或重大特性合入）后更新"现状快照"与"技术债"两节；踩坑只记**已实证根因**，不记猜测。

---

## 一、现状快照（2026-12-18）

### 1.1 总体状态

| 项 | 状态 |
|---|---|
| 主分支 | `main`（2026-12-18 证书核验视觉补读批次 **已提交并部署 18200**；2026-12-14~18 证书核验查验线 P0+P1 及迭代四批；此前 2026-12-04 项目包 RAR 导入、2026-12-02 测试8 run233 跨单位误否决修复批次） |
| 测试基线 | **2305 passed**（2026-12-18 证书核验视觉补读终态实测 8 分 29 秒 **exit 0 全绿**（cert_verify 37 例；两项历史环境债已不复现，见 T19 还清）；2026-12-14 证书核验批次 2273；2026-12-10 实测 8 分 39 秒全量含 RAR；2026-12-09 实测 2207（`--deselect tests/test_rar_intake.py` 排除 11 项 RAR 环境债）；2026-12-04 时为 2045） |
| 数据库 | SQLite + SQLAlchemy 2.0，**25 张表**（2026-12-18 实测 `models.py` `__tablename__` 计数：+`certificate_verifications`；2026-11-10 时 24），create_all 自动建表（dev）；**生产启动不隐式建表**，新增表须跑 `scripts/migrate_*.py`（见 2.35/2.36-6） |
| 部署 | 服务器 Docker 容器 `rpf-agent`（0.0.0.0:18200，`--restart unless-stopped`） |
| LLM | 云端硅基流动 `deepseek-ai/DeepSeek-V4.1-Flash`（本地 Qwen3-8B 已于 10-21 下线停容器） |
| OCR | 远程 PaddleOCR-VL（服务器 16102，嵌入图原图优先），rapidocr 本地回退 |
| 向量 | bge-m3（服务器 16400，TEI /embed），失败回退关键词选段 |
| 运行模式 | `BID_EVAL_AUTO_MODE=1` 默认全自动（LLM 带证据裁决直接收敛终态），0 回退人工三态；`BID_EVAL_SCORE_CLOSURE=1` 默认——任何评分格必须落终态，故障格写显式暂定分（basis=fallback）不留 NULL；**R47（11-28）暂定分+保留续跑**：技术失败格暂定分（确定性已核实小计→否则 0）**计入总分直接排名**（零未定分口径）、`is_final`（可发布）与 `resumable`（可翻案）解耦并存、崩溃模型小计只入审计（`value_source=model_crash` 绝不进分）、收口后自动重试（`auto_retry_count`≤2 防环），回滚 `BID_EVAL_TECHNICAL_PROVISIONAL=0`；新运行 `failure_policy=continue`（故障保留已完成项、运行可落 partial 终态，旧运行缺键为 stop） |
| 价格基准价集合 | **R47（2026-11-30 用户拍板）**：只认**人工确认无效标**（`confirm_reject` → `status=rejected`）+ 机械无效价（报价缺失/≤0）；**资格类 AI 信号（存疑/建议否决/确定性 fail）一律不剔除**——照常评分、照常进基准价；规则自带 2x/0.5x 离群重算与文本门槛（benchmark_gate）保留（非资格信号）；`BID_EVAL_BENCHMARK_EXCLUDE_SUSPECT` 开关**已删除**（防环境变量复活），政策锁测试防回归（见 1.5 R47 / 2.13） |
| 资格审查 | 新运行默认 `qualification_mode=light`（ADR0011 + **ADR0013 三态化**）：确定性预检 + 每家一次合并 LLM 快审（不 OCR、不逐条款），每条必给 **通过/建议否决/存疑** 三态结论 + 每家汇总资格建议（纯投影），结论只报告不阻断计分/排名/价格；建议否决仅来自确定性硬性不符或带逐字反面引文的快审结论（本地核验不过降级存疑），材料缺失/不可读一律存疑；`not_deeply_reviewed` 不再产生（v1 旧数据显示保留）。`BID_EVAL_VETO_LLM` 默认已回到 **1**（`51eeba7`，ADR0007"关闭时不得宣称全自动完成"），`=0` 可回退 11-04 弱化路径；**11-30 起"资格只报告不阻断"在价格基准价集合上彻底落实**（此前 benchmark_exclude_suspect 曾把确定性建议否决剔出基准价——浩鲸实证，见 2.13-5） |
| 执行器 | managed 自动评审执行器（ADR0007/0008）：故障 continue/partial 终态保留已完成项，`POST /api/runs/{id}/resume` 断点续评（R22）；执行器版本默认 V1（`BID_EVAL_EXECUTOR_DEFAULT_VERSION=1`），V2 待真实材料冷缓存耗时至少降 30% 且全矩阵验收后才切默认 |
| 全量出分 | ADR0012/R30：失败格写显式暂定分，矩阵不再有 execution_failed 空格；客观分确定性快路径（material_inventory + objective_fastpath，OCR/LLM 之前短路 count/c61/c62）；主观直评 `BID_EVAL_SUBJECTIVE_DIRECT=1` 单轮出分；严格门槛无法形成基准价时按暂定口径出价格分（`price_provisional`，R29） |
| 材料存在性 | **R43（2026-11-19）**：existence 类计分项（`_objective_form=existence` + `field=items`，如财务制度/银行资信/检测人员/二维码）走 `engine/presence.py` 确定性路由——详细评审索引表指针 → 目录条目 → 标题页定位材料页码范围，页级 `embedded_image_ratio` 判"有没有材料"（整页扫描 ≥0.35 / 拼接扫描 ≥0.15 且正文 <200 字 / 实质正文 ≥120 字含材料线索），**零 LLM、零 OCR** 直接出分，结论标注「材料存在，内容未核验」+ 页码区间抽核；三态：present 给分 / absent 仅在窗口可读且确无材料时判 0 / unverified 落显式暂定（presence_unverified）待人工。多年度按目录年度条目分年判定，主集与替代集任一齐全即满分。样品评审按材料图像页数量档位给建议分（数量代理标注）。开关 `BID_EVAL_PRESENCE_ROUTE=0` 回退 |
| 扫描件模式 | **解析期不做 OCR**（服务器 `BID_EVAL_OCR=0`，扫描页只打标签不整本拒绝）；**评分期按需补读**（`BID_EVAL_SCORING_OCR=1`，11-30 恢复链起）：只对候选材料页中"几乎没有文字"（<80 字符）或不可读/需视觉页做远程 OCR，≤40 页/家（`BID_EVAL_SUPPLEMENT_OCR_MAX_PAGES`）；失败格恢复链先视觉、再有界 OCR（≤40 页/格、≤80 页/家、同页一次，`BID_EVAL_RECOVERY_VISUAL_FIRST=1`）。**主观直评项不进 OCR**（只用解析期文字层，读取缺口记录后定分）；签章类走页图视觉核验 |
| 报告定稿 | 自动运行：矩阵全部落终态即可 final——显式暂定分（machine_fallback）进报告兜底清单**不阻塞**，未完成/失败格阻塞；partial 运行出 partial 报告。历史人工模式：评分侧疑问阻塞，veto/match 疑问降为提示不阻塞（仍列清单） |
| 围串标 | **2026-11-05 整体下线**（跨投标人串通信号 + collusion_check 原语 + 报告附表 A6 + 法规包 REJ-008/009/010 + author 提取链）——围串标由同事的独立智能体负责，本系统不重复（ADR0010）。法规包经 `build_law_pack.EXCLUDED_CODES` 裁剪为 84 条；存量冻结包残留规则走「未知检查类型→转人工」降级（有单测锁死）；报告/矩阵只列示 out_of_scope 留空范围 |
| 证书核验（查验线） | **2026-12-14 起独立查验线**（认证认可统一验证查询）：解析完成自动生成证书清单（幂等 upsert，刷新只置 stale 不删行）→ 三路查验：机构自有查询页自动 adapter（联合智业/天一正 A 级，限速+磁盘缓存+连败熔断；出网白名单 `BID_EVAL_CERT_VERIFY_HOSTS` **默认空=自动查询关**）+ 一键查询链接（按发证机构置顶）+ 人工回填（valid/invalid 必附截图≤5MB、服务端 mismatch 强制优先）；三态 `verified_valid/verified_invalid/unknown`+pending，「没查≠查过没查到」，查无按发证机构确认与否分流；扫描件 OCR 漏识编号走视觉补读（`BID_EVAL_CERT_VISUAL_READ`）。**与评分完全独立**（P2 接线明确不做，engine/ 与两个评分服务 diff 恒为空），查验 job 与评分并行互不等待。见 2.35/2.36 |


### 1.2 分层架构（与 docs/architecture.md 一致）

```
前端 React+AntD ──REST/SSE──▶ API 层（薄，防锚定等边界约束在此强制）
                                │
              服务层 services/（编排，不 import fastapi，CLI 可直调）
                                │
        ┌───────────┬───────────┼────────────┬──────────────┐
     rules/       engine/    evidence/    parsing/     material_index/
     规则编译      纯代码评分   定位+核验     页/条款树      材料四类分类
     骨架+对账    价格/计数    verified     OCR 兜底       规则+LLM 兜底
     12 校验器    三态/主观    唯一写入点                   （10-28 新增）
        └───────────┴───────────┴────────────┴──────────────┘
                    llm/ 网关（缓存/预算/数据分级/JSON 修复）
                    jobs/ 进程内 worker（进度/取消/心跳/僵尸回收）
                    db/   SQLite（单写者；DATABASE_URL 可切 Postgres）
```

### 1.3 评分主链路（现行实现）

```
上传招标文件 → parse（PyMuPDF+OCR → 条款树）
  → compile_rules：确定性表格骨架（零 LLM）+ LLM 分块抽取 → 落库前对账校正
  → 12 条校验器 → confirm → freeze（canonical JSON + SHA-256 前 16 位，评分只认快照）
投标文件上传 → parse → classify_material（材料四类分类，10-28 起自动排队）
  → 抽取报价（price 类页硬过滤检索域，五级兜底）
发起评分 run（managed 执行器调度；light 模式 2026-11-10 起）：
  ① count/客观（existence/items 存在性项先走 presence 确定性路由——索引/目录
     定位+页级图像信号，零 LLM/OCR，R43；material_inventory+objective_fastpath
     在 OCR/LLM 前短路其余 count；快路径未覆盖的再走事实绑定核验；
     材料三态闸门、社保/work_proof 确定性覆盖；
     R0 客观路由：明示档表的 subjective 格改走确定性引擎）
  ② subjective 主观分（默认直评：索引指针窗口页 + 团队表后证书/简历页（只取可读页，
     ≤12）+ 子项关键词页，单轮一次 LLM 出分；无引文/缺子项/材料缺口不挡；
     超上下文改无损拆批（BID_EVAL_SUBJECTIVE_DIRECT=0 回退分层证据簇 K=3 传统路径））
  ③ veto 否决 + match 判断（资格收尾、排最后：确定性三态预检；light 快审结论只报告；
     match 不打分只做形式检查；确定性硬 fail 照出建议否决）
  ④ price 价格分（在全部计分格之后：纯 Decimal 引擎 门槛→基准价→公式；
     门槛缺失/无法形成基准价按暂定口径出分 price_provisional）
  → 汇总/排名（每次从 score_records 重算）→ 报告（矩阵全部落终态即可 final，
    暂定分进兜底清单；veto/match 疑问列清单不阻塞）
```

### 1.4 关键机制一览

| 机制 | 现状 |
|---|---|
| 材料分类（material_tags） | 页级+段级（table/image/text）四类标签；规则优先（目录页/标题链/关键词/碎页继承），LLM 只兜未知页；parse 后自动分类、rescue 失效即删、评分前 ensure_index 补判 |
| 评分检索软过滤 | 类内优先、不足回退全库（类内 ×1.3）；**价格硬过滤**带空集安全阀；chunk_cats=None 时与旧行为逐字节一致 |
| 确定性事实供给（ADR0015） | 检测器结论=有据事实：schema 抑制+重复报 pop+汇流点注入三插桩；宿主合成证据逐字复核（图片页 visual 锚）；正向供给/只升不降/盲态不猜；`_fact_provenance` 全程留痕 |
| 材料门槛 | 细则点名的合同/发票/验收三态（True/False/None），扫描页无特征判 None 不判 False；「不可见≠不存在」 |
| 确定性确定性覆盖 | 社保名单/单位参保证明、work_proof、证书 ISO/CMMI 分列计数、date_valid 落款日期 |
| 防锚定 | `GET /scores/{id}` 未 reveal 服务端抹掉 AI 分，查询参数不能绕过 |
| 可复算 | aggregation_v2 落档（主观分逐格可重算）、`eval_suite --recompute-count`（count 从审计案例重放对照 final）、ground_truth 门槛（逐项 Δ≤0.5 / MAE≤1.5 / τ≥0.9） |
| 数据分级 | confidential 只准本地端点（`BID_EVAL_ALLOW_REMOTE_CONFIDENTIAL` 默认 0） |
| 进度/取消 | SSE + 轮询兜底、逐格 advance、queue_position、心跳僵尸回收 |
| 准入估算（2026-12-01） | 校准 token 估算 `1.3·CJK + 0.7·ASCII + 6000`（run221 216 个纯文本批次无低估，最小余量 393 token）；直接主观超限改走无损拆批；UTF-8 字节上界仅作审计对照 |
| 直评选页（2026-12-01） | 索引指针窗口页（反向页码按末位一致最近页修复、索引门容忍字间空白）+ 团队表起的证书/简历页（仅团队配置类，只取可读页、≤12 页）+ 子项关键词页；可读 = 非空白/非扫描且文字层 ≥80 字符 |
| 签章视觉覆盖（2026-12-01） | 候选盖章页分层（盖章词+须盖章文件名 → 任意盖章页 → 全部非空白页）；单次 ≤48 页（`BID_EVAL_VISUAL_COVERAGE_MAX_PAGES`）、已渲染不重复、每请求 ≤4 图；未覆盖页以结构化 `visual_page_keys` 交补评轮 |
| 终态收尾（2026-12-01） | 视觉/证据核验得出的"存疑"（veto/match）计为终态，不被 closure 覆盖；主观直评的读取缺口与材料证据缺口只标注、不阻塞出分（`_subjective_direct` 豁免） |

### 1.5 精度与速度的当前水位

- **价格分**：与人工报告逐分一致（deviation_deduct 不对称扣率修正后 4/4 精确）。
- **客观/主观分**（浙江中烟四家金标准）：MAE 由 10.93 → **3.63**（材料门槛落地后），Kendall τ +0.67，top2 排名与人工一致。剩余偏差来源：模型判档偏宽松/偏严的方差、材料齐全性人工执行不一致（行业现实）、案例级证明归属口径差（如用友 c47，见 2.3-15）。
- **run77/78/79 三连**（杭州卷烟厂 942N/N7UE，金标准=5 专家个人详评表均值，验收锚）：run78 对照 MAE 8.64、τ −0.33 → 二轮修复（R0 客观路由/R1 窗口延伸/R3 计数严格化，`1a35ff8`）命中 6 格客观档表；run79 业绩回归（tier 形状 bug）已修（见 2.3-18）。验收门槛 `eval_suite --validate`：逐项 |Δ|≤0.5、MAE≤1.5、τ≥0.9 + `--recompute-count` 逐格可复算。
- **速度**（run79 冷缓存实测 75.2min 拆解）：count/案例核验 **57.6min（76%）**、subjective 10.4min、veto+准备 6.8min、price <1s。同项目热缓存重跑 26.6min（**缓存冷热差一倍以上**，见 2.4-6/2.4-10）。11-03 提速轮（`f69fe44`）：契约失败修复重发、SDK 隐藏重试归零、分类批并行；11-04 veto LLM 深评默认关（省 veto 段全部 LLM 调用；**11-10 起默认回到开**，见 1.1）。
- **R30 全量出分实测**（2026-11-10 服务器）：KDK2 run104 **399/399 格 83 秒**、0 failed、0 暂定分、价格 7/7、报告 final（热缓存 + 客观确定性快路径）；run105（1X7E 204 格）约 30 分钟、run106（N7UE 248 格）9 分 48 秒均 0 failed 报告 final，各含 5-6 个显式暂定 0 分（列报告兜底清单待人工复核）。MAE/τ 金标准口径不变（见上），冷热缓存差异仍是一级变量（2.4-6/2.4-10）。
- **R31 资格三态化**（2026-11-16，ADR0013）：消灭"未深评"——资格/符合性每条必给通过/建议否决/存疑（machine_status `pass/fail/concern`，"建议否决"为 lightweight 显示标签）+ 每家汇总资格建议；LLM 否决必带逐字反面引文（`_verified_counter_quotes` 本地核验，伪造/缺失降级存疑），引文落库 role 按 score_type（`_persist_verdict_citations` 迁至 `evidence/verdict_citations.py` 共用）；schema v2（`_valid_cell` 兼容 1/2）；快审 prompt `2026-11-16.qual-light.2`。
- **R32 价格门槛读数修复**（2026-11-16，run 119 诊断）：`_price_stage` 的基准价门槛（如 70% 技术门槛）改读**已定格**上游分数（含收尾暂定兜底分），只有真正无分数才按"未剔除"暂定处理——旧实现按 worker 完成集判断，收尾兜底格被误判"分数未完成"→ 整体放弃门槛（run 119 实证基准价算错）；门槛输入含暂定分时 price_provisional 标注+审计字段 `gate_fallback_criteria`。回归锚：规则原文逐字口径（实验室设备第一批：≥6 截 1+1 两次平均+0.4/0.6+70%门槛+倍半价）代入人工门槛结果引擎逐分复现 49.76/50.00/44.80/49.30（test_price_family + test_price_stage_gate）。
- **R33 偏离表计数防目录中毒**（2026-11-16，run 119 价格分根因闭环）：c27 技术指标符合性（20 分扣分制）旧计数器取"偏离表"首个标题命中+4000 字数字行启发式——首中落在**目录/规则引文**（"2.4……25"、《2.4 技术偏离表》），窗口全是目录行 → 缺失0/负偏离0 → 全员满分，纳德人工实扣 11 条负偏离（20→9）被漏 → 技术总分虚高 11 分跨过 32.2 价格门槛 → 基准价错 → 价格分全错。重写 `_extract_deviation_counts`：① 按状态词密度选真实表区间（无偏离/正偏离/负偏离列词，目录/引文密度为 0）；② 行状态按列词计数（管道单行表按行、多行抽取按序号行+状态词行双锚点切块）；③ 规则引文/注脚行排除（"每…扣""视为""注："）；④ 边界只认"注："表尾脚注（单元格换行会伪装章节标题，run 119 实证"3.1 验收前…"类条款行撞标题停止线）；⑤ c31（缺一个扣0.5分，field=certificates）改按**有效证书份数**计分（不数偏离行；扫描件未检出→unresolved 显式暂定 0 待人工）。**四家真实标书全文验证：c27 20/20/20/9 与人工逐分一致**（test_new_primitives 31 passed + 真实语料手工验证）；c27 修好后纳德技术分 <32.2 被门槛剔出 → 最佳报价值=仪衡 8,170,465 → **价格分 50/49.76/49.30/44.80 与人工逐分一致**。
- **R34-R36 评分可靠性三连**（2026-11-17，测试11 run124/125 两轮实证）：①任务队列关键路径优先调度——规则编译被 40 个扫描件解析饿 54 分钟（页面哑等"尚无评分规则"），现 compile_rules/evaluate/报价/导入优先 + 招标/补遗解析 critical 插队，规则页显示排队/编译/失败三态（详见 2.4-13）；②价格证据循环逐家隔离——一家 DOCX 报错把 5 家确定性报价分连坐清零（同源文案铁证），现单家证据故障只降级展示不连坐（详见 2.8-8）；③_load_pages 逐文档降级——一个坏附件（.xls 解析失败/.docx 嵌图）抬走整家技商分，现可读文档照常送审 + 「送审范围限制」缺证存疑不硬判 + 全不可读=读取故障未定分（详见 2.8-7）。三者同源教训：**批量处理里的单点故障必须逐项隔离，机器看不见 ≠ 不符合**。
- **R38 评标细则抽取确定性归正**（2026-11-18，利群商标条盒 PRJ-20261117-8BTI 实证，ADR0014）：三级表命名分值 cell 解析（"技术研发（0-2 分）"→子项名+分值，14 行蒸发根因）+ 权重表假项四道防线（骨架跳表/空行过滤/抽取剪枝/normalize 退役）+ 主/客观列=score_type ground truth 全面覆盖（match 带分值归正、全有全无 subjective 代判披露、MATCH_WITH_SCORE/OBJECTIVE_AS_SUBJECTIVE 校验、prompt 措辞纠偏 PROMPT_VERSION 2026-11-18.1）。教训见 2.6-6。
- **R39 确定性事实源接入证据闸门**（2026-11-18，利群评分 cert_section_present 悬置实证，ADR0015）：检测器结论=有据事实（供给清单+schema 抑制/pop/注入三插桩、宿主合成证据逐字复核、图片页 visual 锚），推广至证书三件套/案例布尔 overlay 移植入/经验证明·社保存在性页锚/deviation_counts 区间页锚；正向供给、只升不降、盲态不猜（详见 2.9）。
- **R41 解析上限事故修复**（2026-11-18，run129 利群商标条盒 11 家技术分全 0 实证）：主根因是**主标书 PDF 160–426MB 全部撞 200MB 解析上限被拒**（项目包 zip 上限 11-17 已放宽 8GB，两者没联动）+ 一个 160MB 文档心跳超时 ×3 放弃永挂 pending + 7 份 `.xls` NOT_SUPPORTED——每家只剩报价表 2–5 页文字 → 主观项 0 分、count 项 no_facts 暂定、否决存疑（价格分正常）。修复：`max_parse_file_bytes()`（`BID_EVAL_MAX_PARSE_FILE_MB` 默认 4096，与 200MB HTTP 上传限额解耦）+ xlrd `.xls` 解析（`parsing/xls_text.py`）+ 逐页心跳 `JobContext.beat`（长解析不再被判僵尸）+ 僵尸解析任务判死时同步置 Document `failed`（PARSE_ABANDONED，不再永挂 pending）+ 结果页解析健康度告警（可读投标文本 <5000 字 → "主标书疑似未解析成功"）+ `create_run` 防线（tender/bid 文档仍解析中禁止发起评分，杜绝输入快照漂移 Conflict）。详见 2.1-8/2.1-9。
- **R42 扫描件标签模式与评分提速**（2026-11-18 晚~11-19）：run137 曾因逐格证据补检 OCR 触发 2.8 万次请求 10 小时不出分 → 收窄触发条件后按用户指令落地**扫描件不做内容 OCR、只打标签**（`BID_EVAL_OCR=0` + `BID_EVAL_SCORING_OCR=0`，扫描页不拒绝、不作读取故障、留 `scan_unverified` 报告标注；**2026-11-30 起评分期 OCR 恢复"按需补读"——`BID_EVAL_SCORING_OCR=1` + 视觉优先恢复链，见 1.1 扫描件模式行**）；解析期 OCR 页并行（`BID_EVAL_OCR_PAGE_CONCURRENCY=4`）+ 预算内材料页优先（`_ocr_priority`）；评分并发解封——旧代码三处 `min(8, …)` 硬顶换 `llm_concurrency_ceiling()`（`BID_EVAL_LLM_CONCURRENCY_CEILING` 默认 32，生产 24），SQLite QueuePool 5+10 → 20+40/60s，WAL 读写升级锁 3 次重试。结果：11 家全量 run143 916 秒 / run144 **721 秒（1.1 分钟/家）**。详见 2.4-15/2.4-16。
- **R43 材料存在性评分**（2026-11-19，run144 → run149）：run144 中 4 个 existence 项 × 11 家 **44 格全 0**（32 no_facts + 9 家误判"未提供"）——根因不是缺材料，而是证据页整页扫描、纯文本下只剩页眉，模型按"目录/标题不算材料"判缺失。新增 `engine/presence.py` 确定性存在性路由（见 1.1 材料存在性行），索引指针折行修复、扫描页"未提供"防线（confirmed_absent+no_facts 折 0 前查复核页未 OCR 扫描件 → 转 presence_unverified 暂定）、`_valid_cell` "已定格未定分"白名单、样品数量档位。**验收 run149：565 秒，44/44 格 deterministic pass（每家 c16/c17/c23/c29 = 2/1/1/2），no_facts 归零，总分 71.88–85.65（每家较 run144 +6 分），fallback 39 → 3**（剩余 3 个为既有 response_hours/ISO 逐本证据问题，与本批无关）。详见 2.10。
- **R44 资格审查二值化——否决点筛查**（2026-11-23，ADR0017）：用户反馈资格与符合性审查"全是存疑、等于无用"（pass 通道被 8000 字节选降级+prompt 偏保守+视觉事项恒存疑+汇总任一非 pass 污染整家四层堵死）→ 拍板**二值化：通过/存疑**（"不通过"显示为"存疑"，AI 只建议否决不裁决；误否决完全不可允许，"没发现证明材料/资质证明"绝不否决）。通过=未发现确定性否决点（≠确认符合）；否决点只有事实矛盾型预检不符（数值/日期/计数/大小写合计矛盾）与 LLM 逐字反面引文核验命中两类；材料未见/扫描件看不见/快审失败/引文核验不过/签章类一律通过+待人工核对注记（needs_human_check）。每家二值汇总（存疑（建议否决，需人工确认）/通过（N 项待人工核对））；schema 2→3（v1/v2 旧显示逐字保留）；快审预算 8000→24000 字、候选页 4→6。详见 2.11。
- **R45 价格类误否决止血——抽取锚定与范围过滤**（2026-11-24，测试2/测试6 实证）：「投标报价不得超过最高限价」频繁误否决（测试6 海晟/小河流真实报价 179.67万/180万 **低于** 限价 187.2万 却被判"存疑（建议否决）"，人工 5 家全过；测试2 安保/集服同病）。三层根因：①分项合计取全文第一个裸"合计"行，抽到标书**其它表格**的合计（698,010/4,896.28/1.00/353,222.23 实证值）→ `_extract_items_total` 章节锚点（分项报价表/开标一览表）窗口+行级匹配、多值不等返回 None（歧义不猜）、弱语境标签退路、数量行防护；②`_check_math` 对任何 math_relation 条款**无条件三查**（限价/大小写/分项合计），分项假冲突挂到"不得超过最高限价"条款名下（归因错）→ `price_limit.infer_math_scope` 从条款原文关键词推断 {limit,arith} 范围：**限价条款只比限价**；条款明文涉及"大写/小写/算术/不一致/分项合计"才比算术一致（0.01 财务舍入容差）；scope 推不出→unknown 交 LLM/quick（不硬查）；③轻量通道 concern→fail"建议否决"被假矛盾引爆（ADR0017 第3条口径保留——条款明文覆盖的**真**矛盾仍建议否决，前缀统一"事实与规则原文矛盾"）。附带：报价万元换算（"投标总价：179.67万元"）、开标窗口限价护栏（数字前侧限价语境候选作废，防把限价当报价）、限价缺失→pass+待人工核对（不虚称"未超限价"）、抽价 conflict 判定 0.01 容差。开关 `BID_EVAL_MATH_SCOPE_FILTER=0` 回退无条件三查。详见 2.12。
- **R46 限价确定性解析 + 税口径决策表**（2026-11-24）：限价数字此前**无确定性来源**——LLM 自由填 params（prompt 未约定键名/单位）、`max_yuan/max` 与 `max_amount_yuan/yearly_*` 双键名互不认、无万元换算、缺限价按"宁严勿纵"判 fail（违反 ADR0017"缺证据绝不否决"）、旧库有串用他项目限价 108.12万/3年 判"应否决"实证。落地 `price_limit.parse_price_limit_text`（细则原文确定性解析：总价/分年度/单价型 98230元/万套→kind=unit_price 不冒充总价/万元→元/含税口径含 ☑勾选框形态/税率；多值歧义返回 None+warning）+ 三层取数（`_check_math` 条款级解析兜底、与 params 冲突**以原文为准**留痕；`compiler.enrich_extracted` 编译期烙印规范键，旧包 hash 不变；运行时全文级派生暂缓——条款级已覆盖实证形态）+ `align_tax_basis` 税口径决策表（**不对称停比、双盲照比**，2026-11-24 拍板：一边含税一边未知=误否决高危停比；双盲=双方"原文所写"照比）+ 键名统一三处（is_price_limit_requirement/resolve_price_limit_requirement/_verified_price_limit 走 `resolve_limit_keys`）+ LLM 修正（auto_judge 两 prompt 禁"宁严勿纵"、prompts.py 约定限价键名一律元禁 max_yuan；快审 quick prompt 不动保缓存）。详见 2.12。
- **R47 评分精度三修 + 价格基准价政策**（2026-11-28~30，测试6 run205→run209 实证，`0165c5e`/`cf1a50c`/`64454e8`）：①**closure 覆盖已定格评分**（run205/206 与 run195 同包同材料却翻转 18 分、两次运行逐格一致=确定性非抖动）——`_persist_cell` 元数据漏带 `auto_finalized` → `_valid_cell` 警告闸把全自动定格过的真实评分判未完成 → closure 收口整体覆盖成通用 0（c44×4、c49 海晟）；补元数据 + closure 错误码 `closure_sealed` 留取证标记（2.13-1）。②**P0-A 暂定分+保留续跑落地**（`0165c5e`，落实 11-27 拍板）：暂定值=确定性 verified-only 小计→否则 0、崩溃模型小计只入审计、计入总分直接排名、is_final/resumable 解耦、自动重试（见 1.1 运行模式行）。③**P0-B c43 三件套严口径**（`cf1a50c`）：生产 `.env` 把回滚开关 `BID_EVAL_CASE_UNVERIFIED_COUNT=1` 打开 +「已提供原页→清 missing」分支把确认缺验收报告的案例照样计分（咏数 +4/小河流 +2，人工评语"无验收报告"→0）——开关回正、两处放宽分支删除、`_material_heading_state` 三态诚实化（仅案例块完整可读才判 False）。④**P1 c48/c49 人员业绩**：c48（负责人案例计数）被误路由进年限档引擎、空档表锁 confirmed_absent 0（run195 c48 海晟 人工 4→AI 0）——案例计数形态改落 LLM+vl_rescore、年限档空表不给结论分；绑定断链（姓名对不上）不再锁 confirmed_absent（2.13-2/3/4）。⑤**价格基准价政策**（`64454e8`，11-30 拍板）：资格信号一律不剔基准价、只认人工确认无效标——浩鲸存疑被剔→5 家基准错成 4 家（1718025 vs 1746019.96）→价格分 4/5 家系统性 −1.3；手算验证 5 家全平均下 5 家价格分与人工逐分一致；修复后 **run209 价格 5/5 逐分一致（MAE 0）、总分 MAE 3.24→2.69、逐项 MAE 0.575（历史最好）、排名前三一致**（2.13-5）。测试基线 1918 passed。
- **run221~run228 八格修复（2026-12-01，测试5 N7UE 冻结包 v3）**：run228 **技术失败 0、closure_sealed 0、计分格无缺分**；八格（c16/c37/c54/c66）全部正常终态——北京云锦 c54 由 run222 的 0 → 3.47；c66（合并后的驻厂人员配置项）四家均为**证据化 0 分**（团队表+简历/证书页已进入评审材料，理由逐家可查）。修复链见 2.14。
- **规则抽取**：评标细则 Σ=100 闭合（91→100 修复链：骨架+对账+score_type 校正+父子双计裁剪）；CMMI 认证从 match 判断项改回 count 计分项（见 2.3-11）。

---

## 二、开发踩坑档案（实证根因，按域分类）

> 这些是"再犯一次会花掉几天"的教训。每条 = 现象 → 根因 → 解法。

### 2.1 PDF 解析与 OCR

1. **PyMuPDF 表格视觉行被拆碎**：表格一行按单元格拆成多行 → 需按 y 区间重叠 >50% 合并视觉行。
2. **软换行毁掉逐字引文匹配**：PDF 行尾断词使 quote 匹配失败 → 核验必须走归一化（去空白 L1b）双口径。
3. **整页渲染图送 PaddleOCR-VL 只读回文字层**（"第 45 页"），**嵌入图原图**才能读全（证书页 366 字实证）→ OCR 优先 `extract_image(xref)` 原图，PIL 重编码。
4. **OCR 触发盲区**：「标题+大扫描图」混排页字符数 >30 永不触发 OCR → 加 `_has_large_image`（单图 ≥35%）联合判据。
5. **OCR 标签污染**：PaddleOCR-VL 自表格标签 `<fcel>/<lcel>` 混入文本影响关键词匹配 → 统一 `clean_ocr_tags`（注意服务器 ocr_cache 实证 7.7% 输出带污染）。
6. **纯扫描件无文字层无矢量线**：find_tables 无表可抽，评分骨架回退 LLM——OCR 表格重建是独立大特性，未做（见路线图）。
7. **AGPL 许可决策**：主解析路径曾因 AGPL 避开 PyMuPDF，后反转（决策 0001）——内部自用部署 AGPL 义务可满足；闭源交付场景 `BID_EVAL_PDF_ENGINE=pdfplumber` 一行切回。
8. **解析限额与上传限额是两个闸门，必须联动审视**（2026-11-18 run129 实证，R41）：项目包 zip 8GB 放行解压，但单文件解析还卡 200MB——10 份主标书 PDF（160-426MB）全报 `TOO_LARGE` 静默丢弃，每家只剩报价表，11 家技术分集体归 0（假象是"评分引擎坏了"）。修复：`max_parse_file_bytes()`（`BID_EVAL_MAX_PARSE_FILE_MB` 默认 4096）与 `max_upload_bytes()`（200MB）解耦；解析类 NOT_SUPPORTED 同批补 `.xls`（xlrd）。**配套防线**：①逐页 `ctx.beat`（160MB 文档 350 页 OCR 曾 3 次心跳超时判僵尸→永挂 pending）；②僵尸解析任务判死时同步置 Document `failed`（PARSE_ABANDONED）；③结果页解析健康度告警（`bid_text_min_chars` 默认 5000）；④解析中禁止发起评分（`create_run` ValidationFailed，防输入快照漂移 409 Conflict）。
9. **串行 OCR 是大标书解析慢的主因**（2026-11-18 晚，R42）：1503 页文档 350 页需 OCR，串行 2-7 秒/页 = 30-40 分钟/文档。修复：同文档 OCR 页 ThreadPool 并行（`BID_EVAL_OCR_PAGE_CONCURRENCY` 默认 4，页间独立缓存+原子锁可安全并行）+ 远程 OCR 槽位 `BID_EVAL_PADDLE_OCR_CONCURRENCY` 2→4 + OCR 预算截断时材料页优先（`_ocr_priority`：合同/发票/验收/证书/社保/业绩/设备/ISO 关键词命中页先占预算）；`_remote_text` 熔断计数加锁（并行共享 state）。注意 PyMuPDF `insert_text` 默认字体写不进中文——合成 PDF 测中文关键词必须伪造 layout。

### 2.2 LLM 接入

1. **推理模型 thinking 计入 max_tokens**：预算小会出现 `finish_reason=length` 且 content 为空 → 网关兜底 `BID_EVAL_LLM_DEFAULT_MAX_TOKENS`，空输出+length 抛可操作错误。
2. **vLLM 与云端的 thinking 开关不同源**：本地 `chat_template_kwargs enable_thinking`，云端 `thinking:{"type":"disabled"}` → `_extra_body()` 统一拼装。
3. **模型输出 JSON 坏转义**（`\（`、Windows 路径、非法 `\u`）整段拒绝 → 字符串感知的 `_repair_invalid_escapes`（**合法转义 `\t\n\r\b\f` 刻意不修**，否则破坏真换行）+ 分级宽松解析。唯一入口 `gateway.extract_json`。
4. **402/配额类错误必须 fail-fast 不降级**：余额耗尽时逐格降级会把所有分静默打 0（硅基流动 402 实证，差点当成结论）→ `_is_fatal_llm_error` 穿透隔离。
5. **8B 模型对招标文件的结构化抽取输出量 ≈ 输入 1:4**：8192/12000 输出上限必然截断 99 页文档 → 分块抽取（评标细则章节原子化）+ 放大上下文 + 输出上限三件套。
6. **GLM-5.3-Flash 高峰持续 503**，同账户其他模型正常 → 默认换 DeepSeek-V4.1-Flash，重试退避 4 次。
7. **`chat_json` 的 pydantic 错误会带出 `input` 字段**（含招标原文）→ 已丢弃只保留 type/loc/msg（合规复核堵住的泄露点）。
8. **temp=0+seed=42 下契约失败重试是确定性复读**（2026-11-03 提速轮实锤）：`chat_json` 契约失败按同参数原样重发 2 次——固定 seed 下第 2/3 次输出与第 1 次逐字相同，3 次全废（日志实证：同一「missing items」契约错误重复 3 次后失败，分类 19 次/3h）。修复：attempt≥1 换带 schema 定向的修复后缀（列 out_model 顶层字段名）重发，attempt-0 逐字不变（缓存键保护），成功回填原始键；SDK 隐藏重试（openai 默认 max_retries=2）显式归零——provider 瞬态 4 次 × SDK 3 次 × chat_json 3 次的乘法放大是 run79 count 段 503 重试风暴的放大器。
9. **LLM 案例核验批失败 ≠ 材料确认不存在**（2026-11-04 三态诚实化）：`_llm_verify_cases` 批失败只 log+continue，案例静默缺失 → score_count 走 no_facts 0 分甚至 confirmed_absent——机器故障伪装成了评审结论。修复：batches_failed/batches_total 入审计，批失败>0 → `cases_unverified`+need_human（surviving 案例照计+疑问）；异常兜底 zero_reason 同改。与 2.3-16（定位失败≠作弊）同一哲学链。

### 2.3 评分精度（最大的战场）

1. **【证明材料】段是真实评委的第一道闸门，系统最初完全没有结构化处理**——缺发票/验收的案例被按内容给了分。修复：parse_required_artifacts + 三态闸门 + 逐案例 LLM 核验 + `_sanitize_case` 防作弊（模型曾拿要求文本当齐全引文）。
2. **`document_present` 未定位到 ≠ 不符合**：扫描件证照文本层看不见 → fail+need_human=False 直判否决曾产生 24 条误否决建议。修复：unknown 语义 + scan_hint 豁免（限检索/存在性类，count_at_least 数学类不受豁免——输入是结构化 facts）。
3. **「AI 评审不否决策略」**（用户定调）：LLM 的 fail 一律降级 need_human"AI 存疑"，否决 = 人工确认专属；建议否决者照常评分排名（人工要看"不否决他排第几"）。
4. **类别错标让商务桶恒 0**：category 完全 LLM 自报无代码映射 → category_map 三通道（节点标题链/引文位置回扫/骨架章节）确定性校正，全部留痕。**类别无需猜，章节标题就在那。**
5. **目录/索引页毒化选段**：目录页逐字含评分项名，关键词/向量都把它选第一名，模型只见目录按"只罗列标题 0-30%"打系统性低分 → `index_text_weight` 双路径降权（点线/页码引用行占比）。
6. **清零机制与尺度压缩是人工对标的最大单因**：「证据簇均未给出有效分」→0（+8.22 偏差）、缺 RTO/RPO 要素压 0.4/2（人工 1.5/2）→ provisional 分不再清零 + 完整度主导梯度判档 + 校准档位注入。
7. **count 项 params 常只有 `{"per_item":…}` 无 field**——按名称推断的 `_infer_count_field` 才是真实口径，按 `params.get("field")=="certificates"` 传参静默失效（认证清零回归的根因）。
8. **红线：禁止对着项目答案拟合**。曾用「16 页阈值/3 页阈值」拟合单项目，换项目即误杀；已删除。现行：判定只依据评标细则原文，训练集可校准（测试1 调参、测试2 验证防过拟合），ground_truth JSON + eval_suite 做回归门槛。
9. **失效页码字符串**：LLM 的 page_hint 是"第97页"落库后与 int 比较 TypeError → 引文核验静默降级 unverified。`coerce_page_hint` 入库+核验双入口归一。
10. **业绩"缺证明材料不计分"全军覆没（7.10 二维码项目本地复现诊断，2026-10-29）**：4 家投标全部业绩项 0 分，本地解析（data/diag 隔离库）逐家实证三类根因——①**人员级候选页过滤过狠（主力）**：`_case_candidate_pages` 的 `_person_evidence` 固定词表（项目经理/社保/职称…）把业绩证明材料页（合同/发票/验收扫描页，OCR 文本无人员角色词，如"技术负责人"不在词表）整页排除出 LLM 视野——航天拓扑业绩段 32 页仅 3 页进送审、派克业绩段 44-78 **0 页**进送审 → LLM 只见简历/社保页 → 逐案例判"缺证明材料"（生产 6 条失败文案中 5 条是人员级项）；②**`locate_section` 段定位过窄/错位**：回退 `heading_window` 的 `_BOUNDARY`（技术方案/服务方案…）在**扫描合同页正文**里命中（合同条款天然含这些词）→ 云锦段在 p59 截断（材料实际到 p122+）→ 案例 unlinked/scan_unverified →「材料页不可读未计」；`index_offset` conf=0.5 弱命中无表头校验 → 用友段错位到技术服务方案章节（112-127，材料实际在 p25-p70）→ rows(0) → 确定性链路整条跳过；③F1 阈值缝隙（classify unreadable<200 vs 救援选靶<800）本项目未直接致害（材料页多为纯扫描 chars<30 parse 期已 OCR 成 ocr_img → 走 scan_unverified 不判 absent），派克 5 个「73 字+0.22 单图」盲区页正确入 ocr_targets。诊断脚本：`data/diag/ingest_qr.py` + `page_evidence.py`（隔离库，不碰生产数据）。**同日修复（636 passed 全绿）**：①`_RE_INDEX_RANGE` 双向语序（页码在前）+ PAREN 限"业绩行"（注意 `re.Match.group` **无默认值参数**，`m.group(3,None)` 抛 "no such group" 被 except 吞——用 `m.groups()` 解包）；②`_BOUNDARY` 命中须在页首 300 字符标题区；③`_case_candidate_pages` 人员级保留材料标题页（发票/验收/中标通知书/业主证明/合同复印件，纯合同头页仍排除）+ section 感知并入段内页（锚点页排前）；④`_low_evidence`（<800）统一 classify/选靶口径、scan_unverified 入靶、max_total 块间轮转（无预算时 per_block 即上限，第二轮追加不得失控）；⑤闸门丢弃分账 dropped_false/null_dropped + zero_reason 分离（unreadable/confirmed_absent/type_gate）、`_sanitize_case` 定位失败型降 None（作弊型维持 False）、`_count_zero_warn_entry` type_gate 转人工。修复后 7.10 四家：云锦段 58-59→**57-112**、用友 112-127错位→**45-71**，全部案例 合同✓验收✓、发票页进救援靶；人员级送审页 航天拓扑 3→12、派克 0→9。遗留：B2（纯扫描业绩表 OCR 行解析）与 E2（类型门槛关键词模型对齐）按计划后置；部署+服务器 7.10 重跑+eval_suite 双金标准验证待做。
11. **CMMI 认证被编译成 match 判断项、2 分整项丢失**（2026-10-30 run 68）：细则「具有 CMMI 认证二级及以上得 2 分」被 LLM 抽成独立判断项（`score_type=match` 不计分），四家各丢 2 分；且合并认证项统一 `per_item=1` 会把 CMMI 拉平成 1 分。修复：reconcile 对 CMMI 存在性计分行归 count/`field=cmmi`、`score_count` 加专分支按单一证书计；合并认证项按细则文本解析 CMMI 独立分值（ISO per_item + CMMI 文本分值分别计）。run 68 实证云锦/拓扑 5=ISO3+CMMI2 精确对齐人工，用友 1=ISO 清零+CMMI1。
12. **证据地图类内加成抬高相对阈值、簇饿死成单块**（2026-10-30 run 63）：`chunk_cats` 类内 ×1.3 加成乘进分数抬高 top → 相对阈值 `floor_extend=top×0.75` 饿死邻居 → 簇退化成单块（2000 字符）→ `clusters[:3]` 预算被通用块占满 → 模型只见无关文本按"无证据不评分"弃权 → 0。云锦 c49 三簇全弃权（人工 3.3）。修复：阈值与加成分离（阈值一律用未加成原始分，加成只影响种子排序）+ 复述块全选段路径降权 0.25。
13. **窄版材料闸门：机器"没找到"≠确认缺失**（2026-10-30 run 74）：材料三态=None（OCR 没读出/没绑上/页没送审）的案例旧口径一律扣 0，把管线故障算在投标人头上（用友 c54/c55 材料在、人工给 4、机器判 0）。窄版改 None→计入+标"未核验"+进人工队列，只有=False（可读文本确认缺失）维持 0（规则"不提供不得分"不变）。开关 `BID_EVAL_CASE_UNVERIFIED_COUNT` 默认开、可回退。实证救回派克 c47 0(unreadable)→4。
14. **送审截断让"没看到"伪装成"没有"**（2026-10-30 run 72）：候选页超批数上限被截断（87 页只送审 71、16 页从没给核验模型看）→ 模型"没找到材料"实为没看到 → 误判 0。修复：自适应切批（按内容算所需批数、只超硬顶 ceiling=12 才截断）+ 截断降级（候选页被截断时 `sanitized=="ok"` 的材料 False→None 未核验，防作弊拒绝不动）。
15. **人员级案例类型门槛误杀平台名运维案例**（2026-10-30 run 66）：旧口径"案例名须含运维|维护"把"二维码综合管理平台项目"这类平台名实质运维案例当"集成/建设类"剔除（人工计满分）。改三态：运维类标记保留；明确非运维单一形态（设备维保/网络建设/系统集成/软件开发）剔除；两者皆无→保留+疑问（机器无法确认类型≠确认不符）。同时加 experience_proof 文档级救援（只升不降：五年经验证明在独立人员章节，案例核验链不上→False 误杀，证明页含人名→升 True）。
16. **材料链 quote 定位失败≠作弊**（2026-10-29）：`_sanitize_case` 把"引文回不到标书"（quote_not_in_bid/quote_too_short，OCR 串行噪声最常见）与"照抄要求"（requirement_shadow 作弊）都降 False——定位失败型是机器没核上，改归 unreadable 转人工；作弊型维持 False。同时 dropped_false/null_dropped 分账，零分理由分离（unreadable/confirmed_absent/type_gate）。
17. **material_tags 细粒度标签接进三态判定**（2026-10-30）：`tags_json`（合同/发票/验收/业主证明）已在 ingest 全书打标但 `classify_materials` 完全不读——正则看不见的扫描页短标题，标签层看得见。`page_material_tags`（rule+CONF_STRONG，text_sha 失效剔除）→ classify_materials 在"否则将是 None"分支升 tag_signal，absent 永不翻转。主收益是精度（scan 页 None→True 消假零分），间接提速（tag_signal 块退出 OCR 救援）。
18. **「X得N分」档表被编译成 subjective 丢确定性引擎**（2026-11-03 run78 取证，中科 12 分「该给没给」主因）：服务承诺「4小时内到达得4分,5小时得3分…」、ITSS「四级得1分，三级及以上得2分」、项目负责人「2个经验得1分；4个得2分」都有明示档表，compiler 抽取时已产出 `_subjectivity_hint="objective"` 但**评分侧不消费**——全走证据簇均分丢客观引擎（服务承诺只得 2/4）。修复：R0 客观路由 `infer_objective_route`（评分时路由、浅拷贝 params、不落库不重编译、兼容冻结包），守卫=档表≥2 档且（客观分标注|hint|档表闭合），歧义不猜回退 subjective。run78 命中 6 格（服务承诺 value_tier 四档、ITSS cert_level「三级及以上」语言学展开、项目负责人 count 档、云平台/认证 count_tier、驻厂运维 per_item）。**同根因家族**：单页指针「（39）页」死区间（p39 标题页 41 字符，证书扫描件 p40+ 进不了送审窗口 → R1 `_extend_until_boundary` 窗口延伸+must_include 强制进簇）；计数过宽（驻厂运维 12/12 假通过、云平台证书 5/5 全计 → R3 逐人四链 cert_proof + per-cert 背书三态）。
19. **金额档 tiers 被计数档查表强制归零**（2026-11-04 run79 回归实锤，四家「投标人业绩」4→0）：细则「每提供一个得2分，合同金额30万以上」的 params 带**金额档** tiers（`min_amount_yuan/per_item` 形状，按金额分段的每案例分值），而 R0-3 的 `if params.get("tiers")` 对**任何** tiers 查计数档表（`_tier_score` 只认 `min_count`）→ 无命中 → 强制 0 分；可计 3-10 个案例照样 0；零分理由还谎称 confirmed_absent（案例明明在）。修复：`_tier_shape` 形状守卫——min_count 形状才查档表（低于最低档 0 分是规则本义保留），金额档回退 per_item 线性；双分值同款分支。**教训：同一字段名（tiers）两种语义混用，消费方必须判形状**。同轮零分理由诚实化：案例已计入却算 0（per_item=0 类口径问题）/ LLM 核验批失败 → 新 zero_reason `cases_unverified`（机器故障≠确认缺失≠没抽到事实），强制 need_human+conflict_flagged，报告新疑问类 `count_cases_unverified`。
20. **编译参数偏差是客观分的暗雷**（2026-11-04 记录，未修待审计）：细则「每提供一个得2分、30万以上」→ 冻结包 params「per_item=1、min_amount=100万、凭空金额档 tiers」——这次被封顶救回同结果（4 案例×1=4=2×2 封顶 4），同类偏差下次会出错。方向：编译侧 params 对照细则原文报疑点（不自动改、不拟合）。扫描件业绩表 OCR 行解析（B2）同为遗留大项。


### 2.4 性能与并发



1. **SQLite 单写者**：LLM 并行（Phase1，ThreadPool）+ DB 串行（Phase2）是全系统的固定模式；任何"并行里写库"都会随机锁死。
2. **心跳线程静默停 ≠ 进程死**：僵尸判定重试 3 次每次从头跑，2h40m 换 failed（run 26 教训）；`_heartbeat_loop` 里 `status != "running"` 会 return——线程停止刷新≠进程死。
3. **`_parallel_map` 里配额/预算/涉密类错误必须 raise 穿透**，其余单格 LLMError 隔离降级——两类错误混同处理会批量产假 0 或让整场静默。
4. **强制 0 分短路的返回形状必须与主路径一致**（单出口统一返回 code 而非 dict）——审查实锤：dict 当 `_results` 键 → unhashable 崩整场。
5. **正则回溯 CPU 满载**：`[|｜、.．\s）)]*` 与相邻 `\s*` 重叠在 PaddleOCR 长文本上指数回溯 → 占有量词 `*+` + 行级 match，0.04s 解决 20 分钟满载。
6. **LLM 结果磁盘缓存是重跑提速的正解**（2026-10-30）：`Gateway.chat` 收口（provider.complete 唯一调用点），`data/llm_cache/<key16>.json` 缓存 6 个业务调用点（主观/否决/计数/编译/合并/分类）；键含 system/user/model/thinking/seed/base_url；写盘放 `chat_json` validate 成功后（顺带修"重试命中坏文本缓存"缺陷：失败驱逐内存+盘上文件）。**重跑 24min→46 秒、近零 token、不烧配额**；缓存在 data bind mount 下容器重启不丢。开关 `BID_EVAL_LLM_DISK_CACHE`（pytest 内默认关防跨用例污染，生产默认开）。
7. **缓存的价值不只是快，更是可复现**：云端 DeepSeek 即使 temperature=0，重算 subjective 也会在多格上抖动 ±0.5~3.5 分——run69→70 缓存命中逐分一致 vs 清缓存后 run72 多格漂移实证。**同类重跑一律走缓存，禁清缓存做冷启动测量**（那会白烧 token 且引入 LLM 方差噪声）。
8. **否决 human_only 批量裁决是负优化**（2026-10-30 run 69）：27 条 human_only 合成 6 条/批，调用数降但**单批输出 token ×N、并行变串行**，veto 6.5→9.3min 反而恶化（并发 4 下 N 个单条并行 < 1 个 N 倍长批量）。改默认关（`BID_EVAL_VETO_HUMAN_ONLY_BATCH=0`），恢复单格并行；省配额场景 opt-in。
9. **表路径扩容无收益**（2026-10-30 run 69）：scan_pages 4→8 + 多起点重试，命中率 8→8 毫无提升、count 11→14.8min（纯加 PyMuPDF 解析开销）——表解析失败根因是表格结构解析不出，不是窗口太小。回退 scan_pages=4、移除多起点重试（保留 `parse_case_table_at_section` 入口便于将来结构性修法再接）。
10. **慢的解剖图**（2026-11-03 run79 冷缓存 75.2min 实测拆解）：count/案例核验 **57.6min（76%）**（15k 上下文/批 ≈135-150s/次 × 7-10 批/格 + 上游 503/timeout 重试风暴）、subjective 10.4min（K=3 簇 30-37s/簇）、veto+准备 6.8min、match 1.3min、price <1s。**缓存冷热是最大杠杆**：同项目热缓存 26.6min vs 冷 75min（PROMPT_VERSION 一 bump 全量冷）；放大器是重试乘法（见 2.2-8）与分类批串行。**不加并发**（8 并发已 503）、不减 K、不缩批次——拿准确性换速度一律不做。
11. **veto 执行层 LLM 深评是纯开销**（2026-11-04 用户拍板弱化）：veto 格占全部评分格 83%（法律包 87 条 79 veto、human_only 占 81%）但墙钟只 9% 且零分值产出——「AI 不否决」哲学下 LLM 结论只有 pass/need_human 两种归宿，深评的钱花在"把疑问说得更像样"上。弱化=`BID_EVAL_VETO_LLM` 默认 0：确定性预检全保留（有效期/签章/缺失机器可判的照判），human_only 逐格 LLM 不跑直接 need_human 转人工，确定性硬 fail 照出 recommend_reject（benchmark 剔除通道保留）；报告定稿同步放行 veto/match 疑问（按行判定 blocks_final——auto 下 veto need_human 落 kind="conflict"，按 kind 判会失效）。`=1` 一键回旧路径。
12. **material_index 分类批并行**（2026-11-03 提速轮）：fill_unknown 批间串行 for → ThreadPool（worker=min(批数, llm_concurrency//job_workers)，Gateway 信号量总闸门），worker 只返回结果主线程按批序回写 TagRow——结果/持久化顺序与串行逐字节一致。分类中位 5.8min/文档 → 预期 ~2min。
13. **任务队列纯 FIFO 会饿死用户关键路径**（2026-11-17 测试11 实证）：项目包 zip 一次灌进 40+ 个 parse_document（扫描件 OCR 每个 10-16 分钟），compile_rules 排在队尾 **54 分钟**才轮到执行——规则库页面一直显示"尚无评分规则"，形似解析失败实为排队，编译本身一次成功（29 条 Σ=100）。修复：领取按（优先级, 提交序）排序——compile_rules/evaluate/extract_price/import_bundle 优先，批量 parse_document/classify_material 靠后；招标文件/补遗解析以 payload `critical` 标志插队（解析完即触发自动匹配，同一关键路径）；queue_position 与领取顺序同口径（关键任务排在 running 的普通任务后不报"即将开始"）。注意：①优先级不打乱同类任务内 FIFO 公平性；②critical 标志存 payload 不加列，JSON 路径索引写法（非 json_extract）保住 Postgres 迁移接缝；③多 worker（2.4 历史）只治标，优先级才治本——job 155 队头阻塞与本次队尾饿死是同一枚硬币的两面。

14. **大项目包上传"没有反应"**（2026-11-17 利群商标条盒 3.5GB 项目包实证）：上传界面全程零反馈，最后一个 toast 略过。三因叠加：①`BID_EVAL_IMPORT_MAX_ZIP_MB` 默认 500MB，真实包超限 7 倍（82 文件、第二信封扫描 PDF 单个 100-423MB，解压 4.07GB）；②`imports._save_zip` 先 `file.file.read()` 整包进内存才检查大小——3.5GB 全部传完才回 413（服务器日志实锤 `POST …/import-bundle 413 Request Entity Too Large`）；③上传期间前端只渲染 `<JobProgress job={null}/>`，而它对 null job `return null`——像素级零反馈。修复：Content-Length 预检中间件（`upload_guard`，收 body 前 413 + multipart 8MB slack）+ 流式落盘（8MB chunk 计数、超限即清暂存）+ 限额默认 500MB→8GB / 解压 2GB→16GB + `/api/health` 透出限额供前端预检 + 前端 XHR 上传进度条（已传/总 MB）与持久化错误 Alert。教训：**限额检查必须在接收前/接收中做，"收完再判"等于没有反馈；null-job 进度组件是静默黑洞，异步提交类 UI 必须自带进度与持久错误态**。

15. **逐格补检 OCR 是无底洞——触发条件过宽 = 全量扫描件逐格重识别**（2026-11-18 run137 实证，R42）：`_supplement_pages` 的触发判据是 `source!=text` / 无文字层 / <800 字符——大扫描标书 11 家 × 数十格每格都把同一批下载页重 OCR 一遍，**2.8 万次 OCR 请求、10 小时零出分**。两步修复：①触发收窄到"文本 <80 字符"（`ocr_supplement_min_chars`）+ 视觉只留给签章类；②按用户指令整体关闭评分期补检（`BID_EVAL_SCORING_OCR=0`：`_supplement_pages` 直接返回、`_load_pages`/`annotate_page_readability` 不再把扫描页标 unreadable/requires_vision——否则所有含扫描页的格全兜底 0，run138 实证），保留 `scan_unverified` 标签供报告展示。**通用教训：按格重复的补检必须按"页"缓存/去重，任何"每个评分格独立扫全文"的路径在扫描件项目上都是指数级放大器。**
16. **并发提速的三道隐性闸**（2026-11-19，R42）：①`llm/request_control.py`、`batch_scheduler.py`、执行器 worker 池三处 **`min(8, llm_concurrency)` 硬顶**——`BID_EVAL_LLM_CONCURRENCY=24` 设了也白设，inflight 永远 8（run143 前实证），新增 `llm_concurrency_ceiling()`（`BID_EVAL_LLM_CONCURRENCY_CEILING` 默认 32）全部替换；②SQLite QueuePool 默认 5+10 在 24 并发下耗尽（"QueuePool limit…connection timed out"直接落格兜底）→ `pool_size=20, max_overflow=40, pool_timeout=60`；③WAL 读→写升级冲突 `busy_timeout` 不生效（"database is locked"立即抛，单格落兜底）→ 执行器 `_assess_cell` 外包 3 次退避重试。教训：**调并发时要 grep 全部 `min(8`/硬编码池参数，任何一处没换都会成为新的"为什么并发设了不生效"。**

### 2.5 Windows / 环境（本机开发专属）

1. **bash 控制台中文乱码 = GBK 显示问题**，`PYTHONIOENCODING=utf-8` 解决，文件内容无恙。
2. **Windows 下 curl 内联中文 JSON body 被按 GBK 发送**（422 error parsing body）——中文 body 必须先写 UTF-8 文件再 `curl -d @file`。踩了至少三次。
3. **git archive 在 autocrlf=true 下出 CRLF**，Linux 端 `pipefail: invalid option name` → `.gitattributes` 根治。
4. **服务器 DB 快照必须 `sqlite3 .backup`**：WAL 未合并时 scp 主文件丢最近写入。
5. **kill+重启组合可能留双 uvicorn 并存**（日志交错、job 混淆）→ 用「全杀 CommandLine 匹配 uvicorn + 核对 netstat PID/StartTime」收尾法。
6. **服务器 docker 不认 `--gpus`**（dockerd 先于 nvidia toolkit）→ `--runtime nvidia + NVIDIA_VISIBLE_DEVICES=N`；compose 重建必须带 `-p` 项目名，否则平行项目容器重复抢显存。
7. **`@register` 装饰器下方插函数会把注册转嫁给新函数**（parse_document 变体注册成了别的名字 → job 崩）——新增 handler 必须看清装饰器归属。

### 2.6 规则编译（评标细则抽取）

1. **表头变体谱系**：「评分细则/评审细则/评分标准」×（商务报价/商务技术）复合组名 × 表外报价段 × 跨页续表——骨架正则缺一个变体，12 分就变成 match 判断项（不进总分）。修 91→100 的关键链。
2. **价格公式绝不静默默认**：`or "benchmark_ratio"`、k 缺省 1、家数缺省 5 这类"好心默认"是静默算错的入口 → 识别不出落空串 + `PRICE_FORMULA_UNRECOGNIZED`（error）阻断冻结且排除出 auto 自动采纳。
3. **dedupe 键过粗会误杀同名子项行**：「服务保障情况」下 4 个子项同名不同分值，只留首条 → Σ≠100。键收紧为 (category,name,score_type,max_score) 全同才丢。
4. **冻结包手动 merge 必须先 new_version 派生草稿**——merge_target 指向 frozen 包报「只有草稿规则包可以执行覆盖」。
5. **校验闸门必须对照真实标书形态**：共享边界档位（hi1==lo2）、拆子项主观分——生成样例测不出来，真实文档一来就冻结死锁（决策 0004：端点共享降 warn，数据不改写信数字不信标签）。
6. **三级表命名分值 cell + 权重表假项 + match 带分值三连**（2026-11-18 利群商标条盒实证，ADR0014）：Σ=95≠100 + QUOTE_REQUIRED 双阻塞——①分值 cell 是「技术研发（0-2 分）」命名形态（子项名挤分值列），旧 `_RE_SCORE_CELL` 只认裸分值 → 技术 14 行（32 分）骨架整体蒸发（rows=6/row_sum=28）；②p125「标段|产品名称|所占样品分」权重表数据行按继承列映射成假项（text=""、quote=None，与样品分重复计 10）；③多档/扣分式/二值三形态是 `_score_type_for_row` 正则盲区 + prompt"match（满足条件得分）"措辞误导 → 15 分进了不计分的 match。修复：命名分值解析（sub_name 提取）+ 权重表四道网（骨架整表跳过/空细则行过滤/抽取期剪枝/normalize 退役）+ 主/客观列=score_type ground truth 全面覆盖（`check_infer.classify_scoring_form` 共享决策树）+ MATCH_WITH_SCORE(error)/OBJECTIVE_AS_SUBJECTIVE(warn) + 台账区间分值与资信/样品声明变体。教训：**score_type 一字段两用（算分路由+总分核算）时，凡原文可确定性读出的语义（列标注/分值形态/表分类）必须从 LLM 手里收回；正确性不能赌下一次抽对**。
7. **片段覆盖：同一骨架行被拆成多条子句后不能再按行生成父项**（2026-11-18 测试7-1 一体化运维平台维保实证，PRJ-20261118-RGX5，ADR0016）：骨架第 0 行「投标人实力 0-3 分」被抽成 ISO27001/ISO20000/ISO9000 三条各 1 分子项，`_covers` 要求 40 字符切片命中 → 三条都判「未覆盖」→ 缺口补齐再生成 3 分父项，Σ=103；且生成父项形态是 `existence + max_items=1`，执行层最多只认 1 张证书。修复：reconcile 新增片段覆盖 pass——只当片段引文唯一命中某无覆盖行、分值严格闭合行满分、并集覆盖 ≥60%、主引文无重复时，才把片段登记为覆盖；其余情形（分值不符/覆盖不足/重复/跨行歧义）只写 `fragment_*` 报告、不改数，仍由 TOTAL_SCORE 阻断。同批修 category_map：节点正文含 ≥2 个「X部分（N分）」标记（商务节点并入技术表）时撤掉节点标题的类别权威，避免 30 分技术项被强改 commercial。新增 16 个用例（片段 11 + 骨架 fixture 2 + 类别 3），定向套件 103 passed；全量 1574 passed（另 1 个 `test_pdf_runtime` 既有 paddle 分段 mock 失败与本次无关）；服务器重编译 pkg 63：Σ=100、c18–c20 保留、无 c32、c23–c30 technical。

### 2.7 测试工程

1. **conftest 顶部先 import app.config 是承重的**：仓库 .env 以 setdefault 注入，先导入再 delenv 才能保证测试进程零 LLM 配置，任何意外调用立即 fail-fast。
2. **存量测试默认 `BID_EVAL_AUTO_MODE=0` 守护三态语义**，auto 新语义由显式开启的用例覆盖——两条路径并行不打架。
3. **JSON fixture 三件套**（pages_p*.json + tables_p*.json + expected.json）不收整本 PDF——语料固化与 CI 可行性的关键。
4. **迁移测试用子进程跑迁移脚本**（BID_EVAL_DB_PATH 指临时库），stdout 强制 UTF-8（Windows GBK 教训）。
5. **同码 413 会让"预检中间件"变异体存活**（2026-11-17 变异测试实证）：禁用 `_upload_limit_middleware` 后 `test_content_length_precheck_before_body` 照样绿——`_save_zip` 的同码 413 顶包（code/detail 全同）。断言须钉中间件信封专属标记（message 含「本次约 X MB」）。教训：**两层防线返回同一错误码时，测试必须用带层指纹的字段（消息模板/来源标记）区分防线**，否则外层防线形同虚设而无人察觉。

### 2.8 自动评审执行框架与全量出分（2026-11-06~11-10，ADR0007~0012 / R22-R30）

1. **闭合写兜底必须排除 formula 格**（run98/99 价格全体 0 的根因）：`BID_EVAL_SCORE_CLOSURE` 把剩余失败格定格写 fallback 时若包含价格公式格，价格格被"闭合"短路 → 价格阶段整个不执行 → 全员 0 分。修复：闭合排除 formula，价格走独立路径（严格门槛→暂定口径）。
2. **门槛依赖整段完成会让价格全跳过**（run91：42 个 count 格失败 → 价格 7 格全跳）：benchmark_gate 要求全部商技计分格完成才计价。修复：R29 暂定价格——门槛缺失格按「未剔除」处理出 `price_provisional` 分；门槛无法形成基准价时回退门槛前口径（run98 六家 <70%、只剩一家的实证，禁全 0）。
3. **视觉证据契约强制过严会批量制造 execution_failed**（run87：42 个 count 格 34 个因视觉契约失败）：视觉证据只对 veto/match 强制，count/subjective 可带图不强制（R25）；视觉缺失守卫收窄到资格格（R28）。
4. **格失败≠业务结论**：未检出事实 = 0 分 + 明确 reason（不整格失败、不冒充确认缺失）；资格未知一律 `not_deeply_reviewed` 不伪造 pass；暂定分必须显式 basis=fallback 进报告兜底清单，绝不静默当正式分——**透明兜底与隐藏缺失是两回事**。
5. **客观分确定性快路径把计分从 LLM 手里拿回来**（R30）：material_inventory（合同/证书/人员表，页码绑定）+ objective_fastpath（规则文本→确定性计划）在 OCR/LLM 之前短路 count/c61/c62，run104 因此 83 秒出全量分；解析不到 = 0 + concern，不冒充人工结论。剩余校准项：人员经历/证书等级解析覆盖度。
6. **资格逐条 LLM 深评是可放弃的**（ADR0011 转向的来由）：run85 反复续评 261/434 项、逐条调 LLM/OCR 成本失控——资格改为每家一次合并快审 + 只报告不阻断后，run106 全程 9 分 48 秒。
7. **一个坏附件会抬走整家的评分**（2026-11-17 测试11 run 125 实证）：`_load_pages` 一票否决——天兴（投标分项报价表 .xls 解析失败）、青云（投标人情况表 .docx 嵌入图片无法映射页码）两家 400 页主标书明明可读，技术/商务 16 项却全部被"暂定 0 分"兜底。修复：**逐文档降级**——坏附件记入 unreadable_docs 透明留痕，其余文档照常送审；全部不可读才抛错且定性 `reading_incomplete`（未定分待补读，沿用 run113 语义）不计 0。配套两道保险：①「送审范围限制」注入评审提示词（payload.reading_caveat）——存在未读取附件时缺证存疑不硬判：confirmed_absent 一律 false、不得据此否决、主观分按低档注明；②客观快路径对该类投标人让路（确定性计 0 不安全），走带存疑语义的 LLM 路径。**与 2.3-8/2.4-4 同源的教训：机器看不见 ≠ 不符合，确定性硬判只准用于看得见的材料。**
8. **价格证据循环必须逐家隔离**（2026-11-17 测试11 run 124 实证）：价格段把 10 家串在一个 try 里逐家加载证据页，青云一家的 DOCX 报错中断整环，外层 except 用**同一个异常**给未落库公司批量写失败格 → 收尾闭合暂定 0——5 家确定性报价分（各 40~50 分）被连坐清零。铁证：7 家错误文案一字不差同源（含根本没有 docx 的公司）。修复：单家证据页故障只降级该家证据展示（价格分照落——源自开标一览表确定性抽取，不依赖证据页判读，标 `price_provisional` + `evidence_pages_unavailable` 告警），JobCancelled 仍穿透。**通用原则：2.4-3 的"单格隔离"要覆盖所有批量遍历写格的循环——价格段曾漏网；共享 except 的批量兜底写格前必须自问"这个异常属于谁"。**

### 2.9 确定性事实源与证据闸门（2026-11-18，ADR0015）

1. **检测器结论=有据事实，注入必须赶在证据校验之前**（利群商标条盒实证）：评分报「事实 cert_section_present 缺少对应原页证据」→ 补抽 2 次耗尽 → concern+暂定分悬置——而 `cert_evidence_present` 双通道**早已算出**该事实（四家实证 3/3/3/1 对齐人工），只是旧注入 `_inject_deterministic_cert_backing` 跑在 `_validate_fact_sources` **之后**（活不到覆盖），且仅当模型报了 certificates 才触发。修复：供给清单协议（`_supplied_facts`）+ 三插桩点（schema 抑制→模型重复报 pop→汇流点注入）；宿主合成证据逐字复核，图片/短文本页退 visual 锚，复核不过丢锚绝不放行；`created_by="engine"` 留痕、结论证据检查不认 engine 证据（防洗白空结论）。教训：**"先校验后注入"是时序死锁——确定性结论要成为事实，必须走和模型事实同一条校验门，且门要认它**。
2. **正向供给 + 只升不降 + 盲态不猜**（红线）：检出才供；未检出不供给不否定（机器看不见≠不符合）；案例布尔检测 True 升 None/False、False/None 不降模型 True（overlay 范式）；`detect_cert_section` 三态里 **None=盲态**（无命中且存在零文本页）不供给——先数（OCR 可读、无截图信号）判 False 照旧硬口径，与真实评审一致。页数阈值（五年<3/社保<16）**不复活**（run 54 拟合反实证）。
3. **推广面**：证书三件套逐本锚（find_cert_copy_pages_anchored 恢复被丢弃的 idx→页锚）、deviation_counts 区间页锚（全三键）、四个 overlay 移植入 AS `_verified_count`（补齐"AS 不经 overlay"缺口）、经验证明/社保存在性补命中页列表（person_stats.exp_pages/social_pages）。明确不接：BidFacts 纯值（无页锚=机器口供；bid_price 系已有冻结价通道）。
4. **工程坑三个**：`decision.facts or {}` 空 dict 当 falsy → 注入写进游离字典（pydantic 模型字段写入必须 `is None` 判断）；`_has_fact_source` 的 text 引用要求 ref 带 quote（⊆证据 quote），裸 (document_id,page_no) 只有 visual-visual 才配对；`CollectionCheckpoint` 签名不含 FACT_SCHEMA → schema 语义变更必须 bump VALIDATOR_VERSION（2026-11-18.sources-v2.2）。

### 2.10 材料存在性与扫描件存在性判读（2026-11-18~19，run144 → run149，R43）

1. **"没读到"不是"未提供"——扫描页会同时污染两个方向**（run144 实证）：4 个 existence 项 × 11 家 44 格全 0，一半是 no_facts 暂定，另一半是模型看着页眉 49 字的扫描页写"已完整查阅…确认未提供"（confirmed_absent + coverage_complete=True 照样成立，因为 `_readable` 只看文本非空）。而材料明明都在：宏劲 p1177-1178 资信证明带 OCR 文本、翔港 p898-1257 财务报表是 0.67 占比整页扫描。修复两头堵：**正路**=presence 确定性存在性路由（索引/目录定位 + 页级图像信号，见 1.1 材料存在性行）；**防线**=`_verified_count` 的 confirmed_absent+no_facts 折 0 点前检查复核页有无未 OCR 整页扫描件，有则抛 `presence_unverified` 标记的 LLMError → `_assess_cell` except 转暂定 fallback。**防线不能放 `_finish_decision`**：run146 曾放在那里，模型带着 facts 的 confirmed_absent 走非 no_facts 分支绕过防线（c15 上峰 3 分被误杀），且该位置会拦掉证书事实齐全的正常计数——**防线必须长在"确定性要折 0"的确切代码点上，且只拦"计数确实无事实"的情形**。
2. **索引指针会被 PDF 表格拆成三行**（翔港 doc373 实证）：「见投标文件（898-1257）」/「…得2 分… 财务制度」/「页」各占一行——`_pointer_candidates` 按行 finditer 永远匹配不到 range 变体（`\s*` 跨不过中间的标签行，整页 finditer 也实测无效），line_window 开大又会抢配下一行银行资信的指针。修复：splitlines 后预处理，独立成行的「页」并回最近的上方括号行（行数不变保行距）。**索引/目录解析类正则在真实 PDF 上必须用原页文本做回归，合成文本测不出拆行形态。**
3. **扫描页的标签与图像判据都会骗人，判据顺序就是正确性**：①材料分类器把"只有页码的扫描页"标成 `toc`（桐乡 p1174-1196 审计报告段实测被误杀），`classify_material_page` 必须**整页扫描判定优先于 noise 标签**，标签只管非扫描页；②`embedded_image_ratio` 只取**最大单图**，拼接扫描页单图仅 0.24-0.33 <0.35 阈值（翌星 p1847-1851 实测 45 字页眉），漏 5 页 → 混排判据 `≥0.15 且正文 <200 字`（与 `MATERIAL_IMAGE_MIN_RATIO` 同口径）；③多年度主窗口按**页跨度最大**取（财务报表段才是年度归属的家），否则目录里含"财务"的短条目（翌星 p87-111）抢窗口 → 年度全判 present。
4. **score=None 的 fallback 会被收口覆盖**：`automation_service._valid_cell` 对计分格先 `Decimal(str(final_score))`——presence_unverified（无分待人工）会被判"未完成"，收尾闭合拿 provisional_zero 顶掉。参照 `reading_incomplete` 白名单把 `presence_unverified`/`sample_volume_unverified` 加进"已定格但未定分"（计完成、不计分、不进总分）。
5. **样品数量档位只认图像页且必须落在样品材料段**：纯文字"递交样品要求/封装要求"页（宏劲 p71-72 等）按文字 cue 计数会给放水；标题回退还须要求页首命中"照片/设计稿/样张/打样/彩稿/效果图/实物"。定位不到任何样品材料章节就**回落 LLM 直评**，不强制 0（实物样品本来就不在文件里）。档位是数量代理，结论必须标"质量未核验，最终以样品评审专家分为准"。

---

### 2.11 资格审查二值化与"存疑通货膨胀"（2026-11-23，ADR0017，R44）

1. **"全是存疑"是口径叠加的必然，不是模型不干活**（2026-11-23 用户实证反馈）：三态化（ADR0013）后每条都落了结论，但"通过"通道被四层堵死——①快审只看 8000 字节选，而代码规定节选下快审 pass 一律降级"存疑"（`input_complete=False` → pass 不可达）；②prompt 按"宁存疑不错杀"设计，LLM 默认 concern；③视觉/外部事项（签章、密封、递交时间）按规则恒"存疑"；④汇总"任一非 pass→存疑"，一格污染整家。结果合格标书也只能拿"存疑"，无法回答"过不过"。**教训：保守口径叠太多会把"通过"挤出产出端——否决侧有严格出口、通过侧也必须有出口，否则三态退化成一态。**
2. **二值化的语义锚要写进显示层**："通过"≠"确认符合"，是"未发现确定性否决点"（否决点筛查语义）；"存疑"≠"不确定"，是"建议否决，需人工确认"（AI 不裁决）。所有口径卡/免责声明/理由前缀统一这套措辞（report_service、formal_report 模板、ReportPanel、cellStyle tip），防止下游把"通过"读成背书、把"存疑"读成弃权。
3. **缺证据与反面事实必须分家**：`run_check` 本就内置"机器看不见≠不符合"（document_present/contains_phrase 永不 fail，缺料落 unknown）；二值化把这条推到底——"材料/短语未见"、扫描件看不见、快审失败、LLM 反面引文核验不过，一律落"通过（未见否决点）"+`needs_human_check` 注记，**绝不作为否决点**；否决点只认"提取事实与规则原文矛盾"（数值/日期/计数/大小写合计）与"逐字反面引文本地核验命中"。误否决不可允许、误放靠人工复核兜底（用户拍板的错误预算）。
4. **schema 分流是"旧运行显示不改写"的正确姿势**：判定词表按 payload `schema_version` 分流（v3 二值新词表 / v1/v2 旧词表逐字保留），`_valid_cell`、`derive_qualification_suggestion`、`_report_verdict`、CSV 导出、前端 cellStyle/BucketCards 全部按 schema 分支；`_valid_cell` v3 只收 pass/fail——三态残留直接不收口，逼出引擎口径漂移。**词表改造不要全局改 label：machine_status 词表被收口/排名 veto_flag/确认否决按钮按字面值分支（0013 三重涟漪），只动轻量专用映射。**
5. **待人工核对注记（needs_human_check）代替"存疑"兜底**：签章类、未覆盖、快审失败、引文核验不过、节选覆盖有限、快审存疑线索的 pass 格带 `needs_human_check` 标记，每家汇总"通过（N 项待人工核对）"——N 口径=**非清洁通过格**（含故障兜底/未评残留格，沿 2026-11-16"残留在通过里必须可见"教训），既不否决也不假装查过，人工复核有明确清单。比把它们塞进"存疑"（变相误否决）或塞进"通过"不留痕（误报背书）都诚实。

### 2.12 价格类误否决（2026-11-24，测试2/测试6 实证，R45/R46）

1. **全文首个"合计"行是标书任意表格的合计，不是分项报价表的合计**（测试6 海晟 698,010 / 小河流 4,896.28、测试2 安保 1.00（数量列）/ 集服 353,222.23（部分年度不含税小计）实证，真值≈179.67万/180万）：旧 `_RE_ITEMS_TOTAL_ROW` 裸"合计"行正则命中其它表格 → 假的"分项合计≠投标总价"矛盾。**教训：从拼接全文抽表格数值必须锚定章节语境（分项报价表/开标一览表锚点窗口），歧义不猜返回 None——抽不到（漏比对）是安全方向，抽错（假矛盾）直接引爆否决链。** 正则全部行级+有界量词（沿 `_RE_ITEM_LINE` 防灾难性回溯教训）。
2. **"不得超过最高限价"条款下的失败不一定是限价问题——math_relation 无条件三查的归因错**：`_check_math` 对任何 math 条款都跑限价/大小写/分项合计三项，测试2/6 的限价比较明明**通过**（报价<限价），却因分项合计假冲突在"不得超过最高限价"条款名下 fail → 轻量通道升"存疑（建议否决）"。**教训：检查项必须与条款原文的语义范围对齐（判定只依据细则原文的直接推论）——条款说限价就只比限价，算术一致性只有条款明文涉及才检查。** 范围从 `name/description/source_quote` 关键词运行时推断（不改冻结 params、不改 quick payload 缓存键）；范围内缺输入 → pass+待人工核对（不虚称"未超限价"）。
3. **限价数字无来源 = 误否决与漏判同时存在的温床**：LLM 自由填 params（键名/单位全无约定）、`max_yuan/max`（objective）与 `max_amount_yuan/yearly_*`（auto_review）双键名互不认、"411.50 万元"忘乘 10000 会让全员误否决、缺限价时 LLM"宁严勿纵"判 fail（违反 ADR0017）、旧库有串用**他项目**限价 108.12万/3年 判"应否决"实证。修复：细则原文确定性解析（parse_price_limit_text，含勾选框 ☑含税 口径形态）+ 三层取数冲突以原文为准 + 键归一 + prompt 禁"宁严勿纵"。**教训：参与否决判定的数值只能来自确定性解析或人工确认，LLM 自由参数只做补充不做权威。**
4. **含税/不对称口径是系统性误否决，且口径错标会被换算放大**：抽价通道倾向含税价、限价有的写明不含税（语料 411.50万不含税），口径反了就是同一批报价集体"超限"。**海晟实证（R46 验收中抓到的新 bug）**：口径检测曾取全文第一个"投标总价"的邻域——开标一览表"投标总价（含税）"取的数，却被主 PDF 里另一个"投标总价（不含增值税）"污染标成不含税 → ×1.06=190.45 万 → 误判超限（比原误否决更隐蔽，因数字换算"看起来严谨"）。修复三件套：**口径必须跟随实际取数的 label 位置**（带口径版抽取函数）、label 括号强声明用 match 锚定（search 会错位命中邻域其它 label）、含税/不含税**并存→盲态 None** 不猜 + "含增值税"字面变体（`含(?:增值)?税`，正则漏"含增值税"会让独占信号误判）。决策表（用户拍板）：**单边已知一边未知→停比**（不对称=高危）、口径不同+税率可得→换算比较、**双盲照比**（双方都没标口径是普通标书常态，停比会让限价检查整体失效）。**教训：凡是参与换算的元数据（口径/单位/税率）与被换算的数值同等重要——数值对、口径错 = 换算后的假事实，比不换算更危险。**
5. **1 分钱舍入差不是矛盾**：大小写/分项合计零容差 `!=` 会把分项四舍五入到分、总价取整的正常财务口径标成 conflict（第 4 处在 bidder_service 抽价 conflict 判定）→ 统一 0.01 容差（与 pricing 通道互校对齐；限价比较仍严格 `>`，"不得超过"=≤ 合格）。

### 2.13 评分精度三修与价格基准价政策（2026-11-28~30，测试6 run205→run209 实证，R47）

1. **closure 收口把已定格的真实评分整体覆盖成通用 0（run205/206 翻转 18 分的主因）**：现象=同规则包（67 v2）同材料，run205/206 的 c44×4 从"逐本核验得 3.00 分"翻成 0、c49 海晟从 6.00 翻成 0，**两次运行逐格完全一致**（确定性缺陷而非抖动），被覆盖格只剩通用文案"材料采集或自动评审已按当前材料形成最终结果"、`attempt_history` 空。根因=`_persist_cell` 的 `auto_review` 元数据**漏带 `auto_finalized`**（只写在 raw 顶层）→ `_valid_cell` 警告闸（`if not meta.get("auto_finalized")` + warnings 含 fallback_score → False）把全自动定格过的真实评分判"未完成" → closure pass 的 `is_cell_completed` 短路失效，`_write_closure_fallback` 把整行（含 21 条引文）覆盖成兜底 0。run195 幸存只因它的 c44 走 visual_fallback 落库形状（警告无 fallback_score）。解法：auto_finalized 落进元数据 + closure 错误码 `closure_sealed` 留取证标记 + 回归锁 `test_full_auto_settled_fallback_survives_closure_pass`。**教训：改"定格/收口/valid"任一环必须三处同看——`_persist_cell` 落库、`_valid_cell` 判词、closure 收口；标志位漏带一处，另一环就会把正确结果当未完成清掉。**
2. **技术失败格被定成 final 0 且不可续跑（run166 拍板只落了一半）**：现象=失败格 `resumable:false, is_final:true`，暂定分锁死。根因=`material_review_pending` 在 full_auto 下一律返回 None（resumable 只认 material_pending）+ `_state` 把 is_final 与 pending 绑死 + ranking 116-122 的 `final=None` 强制行与 11-24"暂定分计入总分"拍板注释自相矛盾。解法=P0-A（`0165c5e`）：暂定值取确定性 verified-only 小计（`_maybe_vl_rescue` 挂 `error.provisional_value`）→否则暂定 0；**崩溃模型小计只入审计**（auto_review 两赋值点标 `verified_subtotal_source="model_crash"`，`settled_fallback_score` 滤除，绝不进分——"崩溃小计不外泄"红线保留）；basis 诚实标 fallback（不再伪装 deterministic，报告兜底清单才可见）；`provisional_fallback()` 计入 material_pending → resumable；`_state` 全自动口径下 finalized=全部已落值格（暂定算已落值）→ is_final 与 resumable 可同时真；自动重试 `_maybe_auto_retry`（auto_retry_count≤2 防环）。人工模式契约零改动（安全断言测试全部原样过）。
3. **c43 业绩放水=回滚开关被打开 + 放宽分支叠加**（run205 咏数 +4/小河流 +2，人工评语"无验收报告"→0）：生产 `.env` 有 `BID_EVAL_CASE_UNVERIFIED_COUNT=1`（run159 严口径的回滚开关，config 默认 OFF）→ 未核实案例照计；叠加 `objective_fastpath`「已提供原页→清 missing」分支——把**确认缺失**（三态 False）的点名材料清成未核实照样计分（"提供了案例页"≠"提供了点名材料"），`objective.py` 还有同构分支。解法=P0-B（`cf1a50c`）：.env 回正（注释留回滚）、两处放宽分支删除（False 不得降级，开关开也不行——回归锁钉死）、`_material_heading_state` 三态诚实化（仅 `_case_block_complete` 完整可读块才允许 False，否则 None→严口径剔除+VL 翻案，防 OCR 漏标题造新误杀——confirmed_absent 是结论 0，翻案救不回）。**教训：三态 False 必须只来自"可读确认缺"，任何"没绑上/没读到"都不得被降级成 False。**
4. **c48 案例计数被路由进年限档引擎**（run195 c48 海晟 人工 4→AI 0；c49 同为人员业绩却能算对 6.00——差异即线索）：`build_objective_plan` 对 person_scope=leader 一律给 `leader_experience` 年限档引擎，而 c48 文本是"每提供一个案例得 2 分"（案例计数形态）→ 年限档正则（"N 年以上…得 X 分"）不命中 → 空档表 → `zero_reason=confirmed_absent, complete=True` **结论 0 锁死**（绕过 VL 翻案）。解法=P1（`cf1a50c`）：案例计数形态（"每提供一个案例/每个案例/每人…案例"或 per_item+max_items 且非年限档）→ return None 落 LLM+vl_rescore（`_rescore_person_cases` 已被 test_person_case_matrix 证对 c48/c49 正确）；年限档空表护栏（解析不出档位不给结论分、绝不锁 confirmed_absent）；vl_rescore 空案例分支同样收口——人员证明存在但姓名对不上=**绑定缺口**（run195 c49 咏数 人工 3→AI 0"未检出个人经验证明"），不得锁 confirmed_absent，交回暂定+续跑/VL 翻案，仅人员页齐读且全文确无任何个人证明记录才结 0。
5. **资格存疑被剔出价格基准价 → 5 家基准错成 4 家、价格分全员偏离招标文件公式**（run208 价格 MAE 1.19）：现象=价格分 4/5 家系统性 −1.3（+0.57 一家反向），与人工逐分背离；浩鲸价格格备注明写"（该报价未计入基准价）"。根因=浩鲸资格建议"存疑（建议否决，需人工确认）"命中 `benchmark_exclude_suspect()` 的确定性 veto 信号 → 被剔出基准池 → 基准=4 家平均 1718025（正确：5 家全平均 1746019.96）。**引擎本身无 bug**——本地用冻结公式参数+5 家真实价复算即得正确基准与人工一致分数（54.97/57.68/57.53/54.87/59.86，公式=≤5 家全平均、每低 1% 扣 0.4/每高 1% 扣 0.8、偏离百分率四舍五入 2 位），错在喂给引擎的 excluded 集合。解法=`64454e8`（11-30 用户拍板："即使资格审核不通过（存疑），也要正常进入评分，价格分计算也不允许剔除他，除非人工确定为无效标"）：现行+legacy 双路径删资格信号剔除（recommend_reject/确定性 fail/benchmark_ineligible 全拆），只认 `confirm_reject→status=rejected`（人工确认）+ 机械无效价；`BID_EVAL_BENCHMARK_EXCLUDE_SUSPECT` 开关整体删除；legacy 自动复评不再把人工 rejected 重置回 scored；政策锁测试双向钉死（AI 信号不剔、人工无效标剔）。验收 run209：**价格 5/5 逐分一致（MAE 0）、浩鲸回基准池**；测试2 金程/卓高 status=rejected 仍剔、已对齐价格不受影响。**教训：影响"有效投标人家数"的判定只能源于人工确认或规则明文（机械无效价/离群重算），AI 建议信号改家数=用不确定结论改公式输入，误差会被均值放大到每一家。**

### 2.14 run221~run228 八格技术失败修复链与驻厂合并（2026-12-01，测试5 N7UE 实证）

> 触发：用户追问 run221 八格（北京云锦×4、德勤×2、恒朴×1、成都中科×1）为何标"材料完整度与描述兜底"。逐格读取 `technical_detail` 后发现**全部是系统原因未核完**，不是材料缺口。修复分为六批，每批均以真实运行复核。

1. **准入估算把 UTF-8 字节当 token 上界**（中文约 3 倍高估）：主观直评单批超限直接终结（c54 北京云锦 0 分），且直接路径不拆批而分批路径已有无损拆分。修复：校准估算 `1.3·CJK + 0.7·ASCII + 6000`（216 个纯文本批次无低估；字节上界仅审计）、直接路径超限改走拆批（`b008cbc`）。
2. **签章类否决项的视觉覆盖谓词不可满足**：要求全部非空白页有图，但渲染上限 12 页且每轮渲染同一批（`rank` 确定）。修复：候选盖章页分层、渲染与覆盖同一层、单次 48 页、已渲染不重复、未覆盖页结构化交补评轮；逐批视觉观察检查仅在仍有重试机会时要求（`b008cbc`）。
3. **续跑下视觉升级错误在补评轮前被重抛**：复核轮形同虚设。修复：视觉升级与读取缺口标 `reading_incomplete`，交补评轮（`b008cbc`）。
4. **收尾覆盖已定格结论**：视觉/证据核验得出的"存疑"（veto/match）被 `_valid_cell` 判为未完成，closure 覆盖成技术兜底（审计 `review_records` 双记录可复核）。修复：visual/evidence 基础的 concern 计为终态（`5cc6e27`）。
5. **索引指针窗口失效**：投标人索引写反向区间（269-173）被整体丢弃，且 PDF 文本把"见投标文件"拆成"见 投 标 文 件"致索引门漏判 → 直评漏页。修复：反向区间按"末位一致的最近页号"修复（跨度 >40 不猜）、索引门容忍字间空白、`collect_index_pointer_ranges` 按文档并集、直评窗口页优先不占关键词配额（`e6d3038`）。
6. **单人证书分档被逐人统计**：`title_tier/leader_experience` 把团队成员逐人相加（高级工程师 5 人→5.5 分）且不核证书门槛。修复：名称含"负责人具有…证书"+年限分档的主观格不进确定性计划，交 LLM（`e6d3038`）。
7. **团队配置项证据覆盖**：首版团队表选页把扫描页选入直评（rounds=0 不补读）→ 整格 reading_incomplete，已 revert（`f387f7b`）；改为**只取可读页**（排除空白/unreadable/requires_vision/<80 字符），锚点=团队表表头页，向后 60 页取含证书/职称/软考/社保/业绩关键词的页 ≤12 页（`8a4174e`）。
8. **直评改分批后的两道综合闸门**：整本的读取义务检查（17 页不可读）与 missing_evidence 检查（模型继续索取证书/发票）都会让整格失败，违反宽口径"材料缺口只标注"。修复：两项检查对 `_subjective_direct` 豁免（`64af53c`、`f46f445`）。
9. **驻厂三重复合并**（招标第 107 页同一评分行）：c60 驻厂负责人（match，其视觉门槛是失败根因之一）、c61 驻厂运维人员（count，类别误标商务）、c66（主观，名称与正文拼接）重叠 → 合并为一条主观项（满分 6，两子项各封顶 3），保留 v1 历史，新建 v3 包（已确认冻结）。run228 四家 c66 均为证据化 0 分（缺云平台认证/业绩姓名/发票/社保等，理由逐家可查）。
10. **教训**：①扩大直评选页必须过滤不可读页（否则 rounds=0 直接技术失败）；②改动前先用真实页面做离线选页/路由验证（本轮据此发现索引门空格与团队表命中扫描页两处问题）；③生产规则包变更（新建版本/撤回/冻结/发起运行）需逐条列清并取得用户确认。

### 2.15 测试8 run232 客观分对齐（2026-12-02，测试8 YIE5 实证）

> 触发：用户对照人工评分指出 run232 客观分不一致——c29 免费保修人工五家全满分 AI 全 0；厦门东南创晟业绩人工满分（投标文件 p50 有业绩介绍）AI 0 分，并定调「**可以根据业绩介绍直接打分，核验相关证明只是辅助，除非直接检查出不一致的大问题否则应该给分**」。人工基线（`数据001/评分对比/人工评分/测试8.pdf`）：c21 业绩 4/4/0/2/4（焦耳/执锐/思创展/知永信/厦门）、c22 认证全 3、c29 保修全 2、c30 价格逐分一致。离线对齐后三家指标全绿（五家 PDF 全本页文本+find_tables 复放）。

1. **c29 保修全 0**（三层）：①冻结包只留 per_item/max_items 无 engine → 整格掉 LLM 路径不出值——运行时 `infer_count_params` 补推 value_linear（基线 12/步长 12/封顶 2）；②承诺正则不认夹注/括注（「质保期：验收合格后3年」「36 个月（3 年）的免费保修」）→ 标签与数字间允许短插入语、数字后允许括注；③多值分歧被抢值（焦耳「1 年基础+延长 24 月+总计 36 月」并存、思创展 URS 表部件「激光头质保 2 年」带承诺语境拿高分）——**基线+延长句合计总额**（`_RE_WARRANTY_EXTRA`）+ **应答章节窗口**（以评分项命名的独立标题页，如"6.免费保修优惠情况"；索引页/规则原文行排除）+ **语境最优带内取最长承诺**（带宽 2 分，带外偏离表/旧合同条款不参与）。五家均 36 月 → 2 分。
2. **c21 业绩（三路抽取 + 类型闸 + 材料政策）**：①业绩表头只认「项目名称」族 → 真实表头是「采购方名称/买方名称」（知永信/焦耳/执锐），行距 0 的索引指针也扑空（项名与「见投标文件（N）页」隔 9 行）→ 表头族泛化 + line_window=12；②厦门 p50「近三年来完成或正在履行的重大合同情况」是叙述式清单（非表格）→ 新增 `_contracts_from_narrative`（序号、项目名，甲方：…，合同金额：N 万；拍平 PDF 折行/标签列插字后解析）；③「所投产品(烟丝检验仪器）…同类项目」无类型闸 → 思创展的医药洁净案例（尘埃粒子/无菌进出料）会混入 2 分（人工 0）——新增产品类目类型闸（类目 2-gram 命中案例文本，或采购方名含类目字（"中烟/烟草"含"烟"）→ 同类；可评估且零命中 → 剔除记 type_gate；评估不了不猜）；④**材料政策改文档级供给**（用户口径：核验只是辅助）：细则「以上资料未提供的不得分」按**该类材料全篇是否提供过**执行——全篇无此类材料才剔除（先进数通 c50 全篇无发票的严格口径保留），材料在文档里只是没绑到案例行 → 计入+标注；叙述式纯按描述计分。离线复放：知永信 2/焦耳 4/执锐 4/厦门 4/思创展 0（type_gate）。
3. **c22 执锐 2→3**：职业健康安全证书本体是扫描图、页上只有「5.3、职业健康安全管理体系认证证」小节标题——facts 中文证书键缺环境/职业健康两族 + `_certs_from_pages` 只认证书页特征词不认章节标题式出示。补键 + 标题式证书页识别（短页、编号小节、名词短语，"应提供/评审"等要求句守卫拦下）；`find_cert_copy_pages_anchored` 排除索引/评审表页（规则原文不得冒充证书锚）。
4. **教训**：①值抽取的"多值分歧"必须结合**应答窗口**与**语义聚合**（基线+延长=总额）才能对齐人工，纯语境分会输给部件期限/基础期限；②「未提供不得分」的执行对象是**投标人有没有提供**，不是绑定器有没有绑上——绑定失败≠未提供；③同类项目类型闸要用规则点名的产品类目做正向匹配，零命中且可评估才剔除（医药洁净 vs 烟丝检验是"直接检查出不一致"，多功能测量仪（烟草买方）不是）。
5. **测试**：新增 `tests/test_objective_wide_scoring.py` 14 项；全量 **2013 passed**（含既有 `test_hard_sanction_*` 系列按新文案/新闸门口径全绿）。离线复放脚本：`_scratch/test8/probe_warranty2.py`、`probe_cases.py`。

### 2.16 run233 资格「报价超限价建议否决」跨单位误判修复（2026-12-02，测试8 YIE5 实证，R47）

> 触发：run233 对北京知永信出「建议否决：快审发现明确反面事实——分项报价表载明投标总价（含税）为3604700.00元，超过最高投标限价365万元」——实际 3,604,700 元=360.47 万元 **并未超限**（365 万元=3,650,000 元）。用户指出该误判在多个测试反复出现。三路探查定性 + 规划评审后全面修复（P0+P1，用户拍板）。

1. **根因**：限价条款（check_type=human_only / math scope 空）以 det=unknown 漏进 LLM 快审；payload 里 `facts.bid_price` 是**元**裸串（"3604700.00" 无单位）、规则 source_quote 是**万元原文**（"365万元"），SYSTEM_PROMPT 无单位规则 → LLM 跨单位比数误判；本地核验 `_verified_counter_quotes` 只验引文逐字存在、**不验比较算术**，错误结论随模板落库。R45/R46 护栏（键归一/原文解析/税口径）全部绕过快审链路。
2. **修复**：
   - **限价比对单源化**：`price_limit.compare_bid_to_limit()`（`LimitComparison`）——把 `_check_math` 的 limit 分支原样抽出（键归一→原文为准→税口径决策表→比较，消息逐字不变），`_check_math` 委托它；新增**量级护栏**（限价 <1 万且报价更高 → 疑似未换算万元，落 skipped 不硬判）。
   - **快审 reject 双闸**：引文逐字命中 **AND**「报价超限价族」比较断言经 `compare_bid_to_limit` 确定性复算未被证伪，reject 才生效；复算证伪/不可复算（含税口径不对称停比、限价解析不到）一律降级 pass+线索保留（宁漏勿错杀；真超限由确定性路径硬判）。限价写在其他条款原文时回退全条款扫描（歧义保护不猜）。
   - **纯限价条款确定性前置**（保守谓词：不含缺漏/提供/签署等其它义务；run233 复合句条款仍进快审、由双闸兜底）：within → det=pass 不进快审；exceeded → 确定性建议否决（ADR0017 硬性不符）。
   - **payload 单位标注**：`_facts_summary` bid_price 带"元（=X 万元）"；限价族条款注入 `price_limit_note`/`det_limit_check`（确定性解析值与比对结论）；SYSTEM_PROMPT 加单位规则（万元×10000 后再比、比较型 reject 须给换算后双侧数值、跨单位禁比、单位不明只能 concern）；`PROMPT_VERSION=2026-12-02.qual-light.4`。
   - **P1 同族隐患**：深评 `_verified_price_limit` 量级护栏（报价值疑似万数 → LLMError 补评换算）；抽取层四处万元换算（分项合计/「¥179.67万」语境价/开标窗口「万元」金额/分年度限价「元」字面）。
   - 回滚开关 `BID_EVAL_QUICK_PRICE_RECHECK`（默认开，置 0 停用复算闸门与前置）。
3. **测试8 真实数据复放**：五家标书全本页文本回放 run233 误判文案 → **五家全部降级、不出建议否决**（其中执锐/厦门/思创展为「含税报价 vs 无口径限价」停比形态）；反向桩（真超限 370 万）仍出建议否决。新增测试 20 项（test_price_limit_parse 8 + test_qualification_light 9 + test_facts_open_bid 2 + test_automatic_scoring 1）。
4. **教训**：①引文只能证明操作数存在、不能证明**比较关系**成立——比较型反面断言必须确定性复算；②给 LLM 的金额必须带单位（元/万元混排是系统性误判源）；③「不对称停比」在复算闸门里映射为"不可复算→不支撑否决"，与 R46-A 防误否决方向一致。
5. **测试基线**：全量 **2033 passed**（2026-12-02 实测 4 分 07 秒）。

---

### 2.17 项目包支持 RAR 导入（2026-12-04，`f87e225`，已部署 18200）

> 触发：用户确认"zip 没问题、rar 要修"——此前项目包导入只收 zip（前端 `accept=".zip"` 写死、后端强制补 `.zip` 后缀、`zipfile` 打不开 RAR）。

1. **分派按魔数不按扩展名**：`zip_intake._is_rar` 读文件头 `Rar!\x1a\x07`（RAR4/RAR5 共同前缀）→ `peek_zip`/`extract_bundle` 双入口分派；`.zip` 后缀装 RAR 内容照样走 rar 分支（有测试锁死）。结构识别/安全边界（zip-slip `_entry_parts`、限额 `_check_limits`、包装根剥除、错误码）全部复用 `plan_from_names`——**zip/rar 零分叉**，布局组装抽 `_layout_from_plan` 共享尾部。
2. **解压依赖两层**：头解析（预检）是 rarfile 纯 Python 零外部工具；解压需后端（unrar/unar/7z/bsdtar 之一），`_ensure_rar_tool` fail-fast（探测顺序：`BID_EVAL_UNRAR_TOOL` 显式指定 → PATH → Windows 常见安装路径 WinRAR/7-Zip）——预检就确认组件就位，防"预检过了、建了项目、job 才报缺组件"的脏数据。
3. **Docker 装 `unar` 而非 bsdtar/unrar**（选型源码级验证）：bsdtar/libarchive **不支持 solid 压缩**（WinRAR 默认 solid）与多卷/密码，rarfile 官方表标"Not recommended"；`unrar` 在 Debian non-free（镜像只开 main）；`unar` 在 main 且 rarfile 标 Supported。三处关键语义查 unar 1.10.8 源码（sources.debian.org）确认：①`-o -` 单破折号 = "no files will be created, all data to stdout"（rarfile PipeReader 只读 stdout，匹配）；②stdout 模式下 delegate 返回 stdout handle 后直接 `runExtractorWithDictionary:outputHandle:` return NO——**不会在根目录落 `/____________________` 临时目录**（服务器容器 `--user 1006:1006` 非 root，这点是硬前提）；③CSCommandLineParser 支持 `--` 停止符（rarfile 命令会插入）。
4. **加密/分卷/缺组件给可操作提示**：新稳定码 `RAR_UNSUPPORTED`（`RarUnsupported`，前端显示 message）。头加密（`-hp`）时 rarfile `infolist()` **静默返回空列表**——若不先查 `needs_password()` 会误报"项目包内没有任何文件"（实测踩到后补修），peek/extract 双入口都先判。
5. **测试 2033→2045**（+12：`test_rar_intake` 11 + API 层 rar 202 一项；fixture 三个 WinRAR 生成的 `.rar` 入库 `backend/tests/fixtures/rar/`——standard/wrapped/encrypted，解压类用例无工具环境自动 skip）。**服务器端到端验收**：真实 API 上传 rar → 202 → job succeeded → 招标 2 份 + 投标 5 份入库、投标人自动建档（报价 missing 系 fixture 假 PDF，预期）；容器内 `unar v1.10.8` + `rarfile 4.5` + `tool_setup` 探测 unar 全过；前端 `accept=".zip,.rar"` 在 `ProjectUpload-DXswUDnw.js` 线上 200。
6. **坑**：①dist tar 包根是 `dist/`，`tar -C ~/RPF-Agent` 会解到 `~/RPF-Agent/dist/` 而非 `frontend/dist/`——须 `-C ~/RPF-Agent/frontend`（本次踩到，index.html 哈希比对发现）；②服务器代码备份 tar 被 `diagnostics/` 下 root-owned 文件挡住，`--exclude=./diagnostics` 后成功。

---

### 2.18 满分 Σ≠100 对账修复：模糊覆盖 + 同分近重复裁剪（2026-12-04，测试2 PRJ-20261204-4QO8 实证）

> 触发：测试2 项目（多媒体维保，PRJ-20261204-4QO8）规则包 Σ=104≠100（包 69，draft）。逐条取证：c17「运维需求与重难点分析及解决措施」（LLM 语义化命名，4 分）与 c32「投标方案评析对招标人运维需求…」（缺口补齐生成形态，4 分）同指 p135 评标细则同一行——**c32 是被重复生成的**，Σ=104 的全部来源。

1. **根因（单层失配链）**：LLM 抽取把行文本轻度改写（c17 在「重点、**运维服务的**难点」插短语；引文还带 PDF 列重复「运维服务的重点、×3」）→ `reconcile._covers` 的 40 字切片**精确子串**失配（实证 exact=False）→ 该行被误判「未覆盖」→ 缺口补齐按骨架权威再生成一条同分行条目（c32，名称=组名+行文前缀形态）→ 同一行计两次 4 分。此前只有 TOTAL_SCORE（Σ≠100）一条事后防线，无编译期去重。
2. **修复（三层 + 自愈，`BID_EVAL_FUZZY_COVER` 默认开，置 0 回退旧行为）**：
   - **① 模糊覆盖抑制生成（主防线）**：精确失配但行评分正文被条目文本按序覆盖比例（difflib 匹配块、单块 ≥4 字）≥ `BID_EVAL_FUZZY_COVER_MIN`（默认 0.85）→ 记入 `fuzzy_only` **只抑制缺口补齐生成**，不进 covered_by（不驱动改分/改类型/删条目，「绝不静默改数据」兼容）。阈值实证：同一行轻度改写 ≈1.0、跨行误配峰值 0.33；真实 c17→row3 命中且 17 行零误配。短行（<16 归一化字）不模糊，防同组样板句误配；证据链路禁模糊（quote 核验仍逐字）不受影响。
   - **② 同行同分重复裁剪（行证明）**：同一骨架行被 ≥2 条「整集满分声明」（max==行集满分合计）计分条目覆盖 → 可证明冗余（骨架权威：这行只值这么多），裁剪留痕 `report["duplicate_pruned"]`（用户拍板 2026-12-04「同一行被 ≥2 条计分条目覆盖时裁剪留痕」）。子项拆分（2+2 拆 4 分行）max≠行集合计天然不进候选不裁。
   - **③ 近重复兜底（无行上下文）**：同分+同类别+页距 ±1+内容近重复（双向块覆盖 ≥0.9 或截断型整体含于对方，短句 <16 字只走对称判据防「X得1分」子句误配）→ 裁。覆盖「生成条目 vs 孤儿 LLM 条目」「chunk 边界自抽重复」「存量包自复」。**保留侧选择（`_pick_keeper` 统一口径）**：截断型保**内容更全**一方（截断条目作评分依据会系统性失真——低覆盖片段 vs 整行生成项实证）；对称改写保非生成条目（名称语义化，2026-12-04 拍板）；同侧保先出。**双行映射豁免**：两条各自映射不同骨架行（同文不同行的合法并存）不裁；低于阈值不裁，留待 TOTAL_SCORE 阻断。
   - **④ 存量自愈**：`normalize_package` ⑥b 跑同一 `find_near_duplicate_pairs`（confirm/freeze/merge 自动触发）——已编译的旧包（测试2 包 69）在下一次确认/冻结时自动裁重复；ReviewRecord 留痕，幂等。
3. **同批口径修正（3 个旧用例从「只披露不裁」更新为拍板后口径）**：`test_reconcile_fragments` 三例锁的是 ADR0016 旧 fail-closed 口径（Σ 超出留待 TOTAL_SCORE）——「同一行被两条同分整行条目覆盖」「同句被抽两次」「低覆盖片段与整行生成项同满分双计」均属**可证明同分重复**，现按拍板裁剪留痕（Σ 分别闭合 3/102/100）；分值不等的子项拆分、内容差异大的同行并存维持只披露不裁。
4. **测试**：新增 `tests/test_fuzzy_cover_dedup.py` 7 项（模糊抑制生成 104→100、回滚开关旧行为、同行重复裁剪、孤儿近重复裁剪、分值不等不裁、2+2 子项拆分不裁、normalize 存量自愈——用包 69 真实 c17/c32 文本做回归锚）；全量 **2056 passed**（2026-12-04 实测 4 分 18 秒）。
5. **教训**：①「精确子串覆盖」对 LLM 改写天然脆，模糊判定只能做**抑制性**用途（不驱动改写）才能守住「不静默改数据」红线；②重复裁剪的保留侧必须区分**对称改写**（保语义命名）与**截断包含**（保内容全）——只按"保 LLM 退役生成"会把 34% 片段当宝贝、把权威整行条目裁掉；③测试锁旧口径的（fail-closed 披露不裁）要随拍板同步更新，否则修复被自家回归拦住。

---

### 2.19 重新导入撞来源外键修复（2026-12-04，测试2 PRJ-20261204-4QO8 job 1261/1262 实证）

> 触发：用户对测试2 项目重新导入项目包（`2025-2028年度多媒体系统维保服务.zip`）报
> `IntegrityError: FOREIGN KEY constraint failed`。新建模式导入同一 zip 本地全通（7 家投标人、抽价全出）——问题不在包，在**重新导入的清旧输入**路径。

1. **根因**：`_purge_project_inputs` 删招标侧文档时，`rule_packages.source_document_id`（无 ondelete 级联）还指着它——测试2 的规则包 69 就是从这份招标文件（documents.id=414）编译出来的，`DELETE FROM documents WHERE id=414` 撞 FK。堆栈实录：jobs.error 定位 `bundle_import_service.py:75`。**连带半清状态**：投标人已在各自事务里删掉（delete_bidder 独立提交）、文档删除才失败回滚——项目只剩招标文件+规则包、投标人被清空（job 1262 再跑一遍同样死在同一处）。
2. **修复（`_purge_project_inputs` 两道防线 + `_relink_source_links`）**：
   - **① 先预检后动手**：任一投标人已有评分记录 → 先抛 Conflict，一删不删——旧实现逐个 delete_bidder 中途抛错会留半清状态；
   - **② 来源引用解除+重指**：`rule_packages.source_document_id` / `override_records.document_id` 删前先解除（按 sha256 记账）；新文档入库后重指——**同内容（sha256 相同）重指新文档**（provenance 不动），**内容不同置空留痕**「请重编译规则包」（不把旧来源谎指到新文件）。ReviewRecord 双分支留痕。
3. **测试**：+3（`test_bundle_import`：同内容重指+留痕、异内容置空留痕、预检一删不删）；全量 **2059 passed**。回归锚含一个假阴性教训：**SQLite 空表后 rowid 复用**（新招标文件拿到与旧文档相同的 id），断言"id 必变"不成立——改为 sha256/kind 断言。
4. **教训**：①「清旧输入」凡是跨表删除，先盘点**所有**指向 documents 的外键（rule_packages.source_document_id/override_records.document_id 无级联，是文档表仅剩的两处引用方）；②逐条独立事务的批量删除（delete_bidder 逐个提交）+ 中途异常 = 半清状态，要么预检先行要么整批单事务；③provenance 重指必须内容相等才做，否则宁可置空留痕。

### 2.20 测试1/测试2 客观分对齐人工（run240/241，2026-12-05）

> 触发：用户对照人工评分（测试1 一体化综合门户运维 run240、测试2 多媒体系统维保 run241）指出客观分「完全不一致」，定调客观分严格对齐、主观分 |Δ|≤1 不翻档。**时序事实**：两个 run 均发起于 12-04 17:09 的 `43c1811`/`074d7db` 修复之前，结果天然带病（文档级供给放水 + 年度价误取）。

1. **扫描块材料三态（P0-B/C）**：`material_inventory._case_block_complete` 语义收窄为「块页全部可读」；纯扫描页（文本层只剩页码 **或页眉页脚**——速腾 p82-94 材料扫描页 45 字符层实证）不构成可读性证据（`_repeated_noise_lines` 页码归一收集横幅）；`_score_contracts` 缺口分两态——**确认缺**（可读块内无材料信号/无绑定页）剔除（护住 先进数通 c50=0、集服 c39=0），**未核实**（扫描块）不落终态、转 `material_review_pending`→VL 翻案链（致成 c50/西川·安保 c39 人工计满实证）。
2. **路由与档位**：`person_certs` 证书族解析不出时放行后续路由（c25 职称落 title_tier）；**c22 年限档**新路由（`leader_experience`，案例计数形态仍走 LLM）——年限=项目经历列明的首个类似项目至投标时点（项目周期起始年/落款年，梁会廷 2022→3 年=1 分、周文尧 2018→7 年=3 分、朱方海「共计 6 年」、胡俊无日期→0，五家全对）；c15 补体系认证档（「两项得 1 分三项得 2 分」与资质等级合并，旧只算半边）；c23 角色闸收紧为规则原文「**驻场**人员」；c24 两证齐全以表格解析的本人证书列为准（邻行电工证污染，宋继勇误计实证）；c25 补姓名邻窗职称主张（西川张宏飞资信表「高级工程师认证」）。
3. **承诺类括注误判**：c21「（驻场地点由招标人确定）」是规则说明非投标须载短语（西川人工 2 分被双条件误杀）；**应答索引表的规则复述行**（"…得 2 分；见投标文件（）页"）不是承诺证据（科通 c21 空引用行误命中、人工 0 分）；c27 半时承诺正则放宽（不高于/缩短至/要求…响应时间…一半）+ 分钟算术 + 未命中转 LLM（不锁 confirmed_absent）；c28 清单未检出同转 LLM。
4. **撤回 074d7db 的 CNCA 截图放宽**：人工评审情况说明原文「仅提供认证证书，未提供网站查询截图…得分为 0」属**先进数通**（其 c51=1=CMMI）；诚道 c51=3 并无该缺陷注记——细则「未按要求提供不得分」恢复严格（ISO 需证书+查询截图，CMMI 仅需证书复印件，run216 十六格一致口径）。
5. **VL 恢复链可靠性**：`BID_EVAL_VL_TIMEOUT` 默认 90→180s（多图请求超时实证）；单次 `vl_call` 失败降半批图重试一次而非整格放弃。
6. **工具**：`scripts/eval_test12.py`（score-summary 逐格差距表，新旧码表映射）+ `_scratch/test12/replay_objective.py` 离线复放（真实页+本地 PDF 表格抽取，四判别锚）。**离线复放确定性矩阵**：测试2 客观格 c21/c22/c23/c25/c26=5/5 全对、c24 4/5、c15/c16 转恢复链待 VL；测试1 c11 龙即 6✓ 诚道 4✓+1 待恢复。
7. **测试**：新增 `test_scan_material_recovery.py` 9 项（双向锚）+ 2 个旧语义用例更新（未核实→恢复路由）；VL 超时断言随默认值更新。**补记缺录**：`43c1811`（价格取合同期总价/四级锚点/xls，run240 价格 4/4 与人工一致）与 `074d7db`（客观分回归）两条 12-04 提交此前未入 devlog。
8. **二轮修（run242/243 复盘，`f24e17a` + 续）**：①**待恢复格引文误杀**——待恢复格候选页走 fallback 载荷而非 outcome.evidence（引文通道），页引用误入会在引文逐字核验处 raise LLMError，run242 诚道 c11 已核实小计 4.00 被整格打 0、全部待恢复格死于「引文未通过逐页原文核验」实证；②**VL 幽灵案例**——`_demote_cross_case_bindings` 解除「他人案例块内且超出本案续页窗（own+12）」的材料绑定并降级未核实（run243 集服 c16 虚计 3 分；run245 科通续页 [54,56] 被误整解除的反向实证→续页窗豁免）；③**补读页判缺**——`_block_pages_readable` 要求块页**原生可读**（非扫描/补读/OCR/高图占比页）才允许「确认缺」升级（run245 西川 c16 62 页 supplemented 后 OCR 文本漏识标题被误判确认缺、人工计满实证；机器可见性不完备的页不能证明"未提供"）。run244/245 复验：测试1 c11 四家全对（含致成 6 经 VL 恢复确认、诚道 4.00 小计保全）、集服 c16 归 0。
9. **恢复链送页两分（run247 复盘）**：`_material_recovery_pages` 把整册扫描洪流殿后、格专属候选（待恢复案例块/证书/人员/定位窗）先行；格点名的少量扫描（≤12，absence 防线）保持第一因果页。实证：认证格被送合同发票页、人员格被送企业年报页，VL 推理详实但全部 vl_no_facts（"所给8页均为…"）——VL 不是没看，是**没被喂对页**。**测试基线（2026-12-05 终态）：全量 2062 passed**（5 项 RAR 环境债与干净树一致）。run248/249 终验：测试1 客观 10/16、价格 4/4 逐分、名次同序；测试2 客观 42/50（基线 26/50）、c21/c22/c23/c25/c26 五格×5 家全等。残余客观失败全部沉在 VL 恢复质量/扫描证书抽取层。

### 2.21 满分裁剪误杀兄弟行：测试3 Σ=96（2026-12-05，PRJ-20261205-YZH5 实证）

> 触发：测试3（二维码平台运维）规则包确认时 TOTAL_SCORE 报「各评分项满分之和 96.00 ≠ 100」。逐条取证：c27「项目负责人业绩」（4 分，p94）与 c28「项目团队业绩」（4 分，同页）是评标细则**两条独立行**，编译产物本来 11 项计分=100；确认触发的 `normalize_package` ⑥b 把 c28 判成 c27 的「同分近重复」退役（review_records 45018 留痕），100−4=96。

1. **根因（2.18 近重复兜底的假阳性）**：c27/c28 的 description 各约 260 字，其中【证明材料】1）~4）**逐字相同**（同组行共用附件要求样板），仅开头计分正文不同；`_item_desc_n` 把整段 description 计入相似度 → 双向块覆盖 0.903/0.953 越过 0.9 阈值 → 误判「对称改写」。两条 source_quote（评分表逐字原文）相似度仅 0.52，是现成的反证。
2. **修复（三层，`reconcile.py` + `rule_service.py`）**：① **比对面剥离样板**——`_strip_material_block` 去掉【证明材料】起至文末后再算覆盖率（真实两条 0.52 < 0.9），`_item_content_n` 同步剥离 description/required_evidence 样板；② **引文一致性闸**——无行上下文（`find_near_duplicate_pairs`）时，两条都有 ≥16 字引文则引文之间也必须近重复（不同评分行的逐字引文必然不同）；同行裁剪有行证明，不启用（防不同引文片段误放走）；③ **满分硬闸**——`normalize_package` ⑥b 只在「本轮裁掉后合计仍 ≥100」时执行，Σ=100 的闭合包一律不动（真重复但裁掉即破满分的，保留双条目交 TOTAL_SCORE 阻断人工）。第③层单靠任一前层失效也能把 96 挡在门外。
3. **测试**：`test_fuzzy_cover_dedup` +2（真实 c27/c28 文本：`find_near_duplicate_pairs` 不配对 + normalize 后 c28 存活、Σ=100）；存量自愈用例补 96 分垫底（Σ=104→100 仍裁）。全量 **2064 passed**（+2；5 项 RAR 环境债与干净树一致）。
4. **教训**：①「同组兄弟行」是中国式评分表的常态（人员/团队、年度/总体、分项/合计），相似度判定必须**先剥离行间必然相同的附件要求段**；②自动删除类自愈必须带**总量守恒闸**——删除只能作为「超满分」的补救，不能把闭合包改成缺分包；③编译期（有骨架行证明）与存量自愈（无行上下文）的判据强度要分层，别让弱证据路径复用强证据语义。

### 2.22 测试1-4 业绩/人员/档位对齐人工口径（2026-12-05，runs 250/249/251/252 实证）

> 触发：用户对照人工评分（测试1 run250、测试2 run249、测试3 run251、测试4 run252）指出业绩类 AI 大量 0 分。逐格取证：测试3 c27/c28 各 4 家全 0（人工合计 28 分）；测试2 c16 速腾/西川 −11；测试1 c19/c20 龙即/诚道 −13.5；测试4 c17/c24/c25/c26 多格 0。用户拍板：**材料存在即计分（人工口径优先）**，投标人业绩有清单条目即计分，人员情况表/简历+社保即可；确认缺仍 0。

1. **公司业绩（`objective_fastpath._score_contracts`）**：材料缺口分政策。`BID_EVAL_COMPANY_EVIDENCE_POLICY=table_document`（默认）下，扫描/不可读块（pending）与文档其他位置已提供材料 → **计分并标注“未核验”**；只有可读块内确认缺且文档无该材料才 0。旧逐案例严格闸保留 `case` 回退（`BID_EVAL_STRICT_MATERIAL_PROOF` 兼容别名）。云锦 c20（合同/验收 True、发票 None）不再整案 0。
2. **人员业绩（`vl_rescore._rescore_person_cases`）**：五年闸消费 `social_months≥60`、劳动合同起始年、中文“十多年/十余年”、`person.years`；成员闸接受人员表项目经历行 + 社保（标注“合同未体现姓名”）；只有确认缺/姓名不匹配才 0。`vl_facts._merge_person` 把 social/years 写回人员记录（只升不降）。龙即王耘（劳动合同 2016+24 月社保）、派克戴潮水（60 月社保）、用友金晓玲（团队表+社保）恢复计分。
3. **规则编码**：金额档支持区间/≥/及以上/超（测试4 c17 50-100万 0.5、≥100万 1；测试2 c16 50万+ 2、超100万 3）；ITSS 等级档（测试4 c14 四级1/三级2）；测试2 c15 体系认证档 backing None 也计入；测试4 c24 证书门槛+经验案例档（2/4案例→1/2）；测试4 c27 驻厂人员云证书+社保+项目经验每人1分（恒朴 3/人工0 假阳性修正）；`_infer_count_tier` 在人员/经验语境 PERF 优先于 CERT，`_MEMBER_KW` 补驻厂。
4. **主观/假阳性**：索引指针窗口 `line_window` 3→12、团队证书页门槛放宽到项目技术负责人/驻厂人员、窗口 80/上限 16（测试3 c25、测试4 c25/c26 送页缺口）；服务承诺响应小时多值取承诺带内最短（测试4 c30 公众 0.44/人工4）；增值服务排除合同责任/违约条款、长条目 120 字（测试3 c29 派克 3/人工0）。
5. **工具**：`scripts/eval_test12.py` 扩为测试1-4 四 run 逐格差距表（`--runs 250,249,251,252`；测试3/4 人工长条目前缀映射；价格无 price_scores 时回退 summary.price）。
6. **测试**：新增 `test_person_evidence_social` 7 项、`test_value_items_strict` 2 项，补金额档/ITSS/两段认证/增值服务/响应小时/团队选页锚；全量 **2082 passed**（+18；5 项 RAR 环境债与干净树一致）。**待验收**：新 run 253/254/255/256 已发起，按“客观逐格一致、主观 ≥90% |Δ|≤1”复核；规则包 v2 参数重建（用户拍板重编译）待本轮结果确认后执行。

### 2.23 2.22 的严口径回修与验收复盘（2026-12-05，runs 253-266）

> 2.22 上线后按新 run 逐格验收，发现“材料存在即计分”在部分格放水过头；回修三条：①文档级供给只认**未绑定到其他案例**的游离材料页，且正文合同块（source=text）必须有本案绑定的发票/验收/业主证明，只有业绩表行（source=table）保留扫描块豁免（测试1 c11 先进数通 6/0、诚道 6/4）；②五年闸证据短语与姓名邻窗 400→120 字（大表页表头不被任意人借用）；③金额档去重（description/source_quote 重复规则导致 c17 分档空）与 `score_objective` 使用 `plan.params`（c24 重路由后被旧 params 覆盖）。

**验收快照（2026-12-05 晚）**：测试2 run259 客观 44/50、测试3 run265 客观 14/20、测试4 run263 客观 20/30（基线 42/50、10/20、11/30）；主观 19/30、13/20、50/55。剩余客观缺口集中在**抽取层**：人员表云平台/PMP/社保列解析、业绩表宽表、扫描证书/社保页 VL 事实合并；主观缺口集中在 1-2 分档校准与测试3 c25 送页。**已修复**：测试4 邮电 c17 业绩表在索引区间后段 p58（旧实现只扫 section 起始 4-8 页，抽到 p39 评审索引噪声）——`_find_case_table_header_page` 严格优先“序号+项目名称+金额”表头 + `parse_case_table_at_section` 区间内二次定位，p58 七行金额全部抽出。**用户拍板（2026-12-05 晚）**：①下一阶段继续抽取层；②测试1 先进/诚道“材料存在即计分”导致的 AI 高于人工维持现策略（接受差异）；③暂不重建 v2 规则包（运行时引擎已覆盖参数，剩余是抽取）。全量 2082 passed（5 项 RAR 环境债）。

### 2.24 人员表/简历/证书索引抽取层（2026-12-05，P0；测试4 c16/c24/c27、测试3 c27/c28）

> 2.23 复盘后用户选择「继续抽取层」。离线用 focus4 备份库页文本 + 本地 PDF 复放（`_scratch/test34`，不跑 LLM/视觉），逐人核对。

1. **人员表**：续页判定去掉「脚注整页拒绝」（恒朴 p99 丢失 6 人、中科 p119 丢失 5 人），续页窗口 +3→+10（公众 p317-324 13 人）；无「人员情况表」标题的页用 `_is_personnel_table_page` 表头特征兜底（用友 p73）；姓名标签黑名单（云锦把「人情况表」、用友把「经理的项」当负责人）。
2. **简历/负责人表单**：负责人姓名三种版式（姓名后置/前置/隔列）；负责人表单是单人页 → 本页证书归属本人（公众 p316 余越 PMP/信息系统项目管理师、云锦 p115 姜维 阿里云Apsara）；交错列职称（西川 p48「高级工程/职称/师」）；项目行覆盖日期区间、行内序号、近两年业绩列表；简历「主要项目经历」逐条补 `project_rows`，姓名单字差异容忍（史鲸锋/史鲸峰）；逐页横幅与招标项目名从项目行剔除（航天 c27 3→1 案例）。
3. **证书**：人员表证书列清页码指针（`PMP-99-`/`HCCDP-138-`），白名单补 HCCDP/HCIA/HCNA/ACE/ACA/Apsara/天翼云高级开发工程师；证书索引「姓名：（阿里云ACP证书）」、项目成员申报「项目成员X：具有…证书」、评审索引「驻厂运维人员：…云平台证书」三种格式挂证（只挂已识别人员，不造人）。
4. **社保三态**：仅章节标题/纯扫描页不判 `False`（公众 p326、咏数 p160），可读逐人名单且全部社保页可读才判确认缺；单位汇总页全员 `True`。
5. **计分**：c16 新增 `person_cloud_tier`（云平台专项小节 + 团队云认证按厂商族去重；无 7.7/2.7.7 小节保持 0，对齐公众/邮电人工 0）；c24 证书门槛只认证书清单且须在团队表（邮电负责人表单、中科职称文字 0）；c27 驻厂=云证书+社保非确认缺+项目经历（咏数无项目经验 0）；c14/c15 证书扫描页有 ITSS/ISO 标题时 `no_facts` 交视觉恢复链（不落确定性 0）；用友五年证明接受项目起始年区间。
6. **同案合并**：同一页块 + 一条金额缺失 + 名称共享 ≥8 字 → 合并（咏数 c17 宽表碎名重复 +1 修复）。
7. **离线复放**：测试4 c24 5/5、c27 5/5、c16 4/5（中科扫描证书留视觉）、c17 5/5；测试3 c27 4/4、c28 3/4（航天扫描业绩证明留视觉）；新增 `test_person_table_parsing` 13 项，全量 **2095 passed**（5 项 RAR 环境债与干净树一致）。

### 2.25 证明材料严格口径（2026-12-05，run248 vs 人工；用户拍板：全局严格 + 视觉先核验）

> 触发：测试1 复测2（run248，包 77）与人工差距大：先进数通 c11 6/0、c19 4/0、c20 6/0；诚道 c11 6/4、c19 2/0。人工《评审情况说明》原文：先进“投标人业绩：仅提供合同，未提供发票，未提供验收材料，不符合计分条件，得分为 0”“项目负责人未提供 5 年工作经验证明，得分为 0”。用户拍板：**按细则严格（不全不得分）；扫描/不可读证明页先视觉/OCR 核验，核不到再 0**。

1. **公司业绩（`_score_contracts`）**：细则原文含“不提供或提供证明材料不全的不得分”时，即使全局 policy=table_document 也按逐案例 `case` 严格三件套（合同+发票+验收/业主证明）；确认缺剔除、扫描块转 `material_review_pending` → 视觉/OCR 恢复，恢复不到 0。测试1 c11：先进 pending→0、诚道 4、龙即 6；致成扫描三件套 pending→视觉（人工 6）。
2. **人员默认 strict（`config.person_evidence_policy`）**：五年证明只认负责人表单/简历/社保/VL 事实；团队表年限、毕业时间推算不认（测试1 先进郑峪嘉 xls 30 年 → 0；诚道邵逸超 22 年 → 0）；历史项目区间须延续到近 8 年才认（先进 2007-2013 不认，用友 2018-2023 认）。新增 `PersonRecord.years_source` 溯源（table/text/leader_form/resume/graduation/role_text/vl）。
3. **成员姓名证明**：只认与姓名同页的业主/用户/项目经验/业绩证明/人员清单（不再把任意合同/简历页当证明）。
4. **误判 0 与过松的解法（2026-12-05 run249 复盘，用户提问“怎么解决误判0和太松之间的矛盾”）**：不再用全局松/紧开关，改为**三态 + 已核验小计**——
   - 确认缺（可读页完整、社保确认缺、姓名证明明确不匹配）→ `rule_zero` 0；
   - 未核验（扫描/不可读、视觉/OCR 也读不出）→ `material_unverified`，暂计 0 并显式标注“待补读或人工核实”，**不伪装成不符合**；
   - 部分核验 → 按已核验案例计**小计**，未核验案例只在 detail 标注，不整格 0、也不整格满分。
   人员证明闸**不再送视觉**：run249 实证视觉对同一批扫描页会给出 0（龙即/诚道 c20 6→0）或满分（先进 c19 0→4）两个极端。公司业绩 c11 的视觉恢复保留（run249 c11 4/4 全对）。
5. **离线复放（run249 后）**：测试1 c11 先进/致成/诚道/龙即全对；c19 先进 0、诚道 0、龙即 4、致成 4（人工 2）；c20 先进 0、致成 0（未核验标注）、诚道 1.5、龙即 3（已核验小计 + 未核验标注，人工 6）。全量 **2095 passed**（5 项 RAR 环境债与干净树一致）。
6. **回退**：`BID_EVAL_COMPANY_EVIDENCE_POLICY=table_document|case|wide`、`BID_EVAL_PERSON_EVIDENCE_POLICY=table_social|strict|wide`；旧 FIVE_YEAR/MEMBER_CASE 开关保留别名。

### 2.26 P1+P2 批次：VL 人员事实回写 + 抽取层（2026-12-07，run256-259 验收）

> 执行 `docs/执行方案-20261207.md` 批次一（P1+P2），11 提交、新增测试 45 项、全量 **2140 passed**；冻结基线（test12+test34 三套逐格内容基线）全程 diff 纪律，已对齐格零回归。

1. **P1 VL 人员事实**：①证书写回 `PersonRecord.certs`（四护栏：白名单/姓名证书同页观察/否定语境拒写/`BID_EVAL_VL_PERSON_CERT_WRITEBACK`，修 `cert_proofs` 派生副本共享引用污染）；②社保 months≥6 才置 True、低月不降级已有 True；③「10+年」年限解析 + 姓名/年份同观察护栏；④kind=person 证明旗标同步合同侧 person_states/person_proofs（只升不降）；⑤人员格送页组内权重（人员表 -2/社保证书 -1）。
2. **P2-1 跨页续行合并**：宽表「无序号且金额格空」的长名行并回上行（旧门槛 len<10 漏掉→amount=None 幻影行被最高档 fallback 计分）——恒朴 c17 幻影行消失（7→6 案）；开关 `BID_EVAL_CASE_TABLE_CONT_MERGE`。⚠️ link_case_blocks「保完整行名不被标题覆盖」会因通用前缀顶跑页块定位（t3 两案块页漂移）已撤回，名称显示差异记为已知残余。
3. **P2-2 证书族三层**：A 标题式证书页抽取放宽（等级族/合并词拆分「环境管理及职业健康安全管理体系」「信息技术服务、信息安全管理体系」/无等级家族兜底/行形态放宽）；B 标题式认证页 claim→low（德勤防线不再误杀「标题+扫描图」出示页，清单声称行反例保持 False）；C 体系档**分组计数**（细则 3 计数项①ISO9001 ②环境+职安合一 ③信息技术服务，两项1分三项2分；flat 张数过给 +1）——科通 c15 0.5→3.5→**2.5=人工分毫不差**。
4. **P2-3 增值服务**：首个标题页（评标索引「并具有价值的其它增值服务」）空窗口不再短路返回 + 折行长条目（关键词掉在续行）并行≤120 字补检（只收专项类别词条目、单行已命中不重复）——科通 c28 0→3、安保 c28 2→3（Δ1 补齐）均=人工。
5. **P2-4 金额档**：万元错位量级双闸自愈（镜像 R47 `_MAGNITUDE_GUARD_MIN`，0<amount<1万 且 ×10000 落档位量级才换算+留痕）+ 区间上界「≤/以下」含等语义 + 回退解析器「超Y万」补 min_inclusive。
6. **验收（run256 测试1/run257 测试2/run258 测试3/run259 测试4，已部署 18200 镜像 3fe1c96e）**：

| 测试 | 客观（12-05→现） | 价格 | 主观（12-05→现） |
|---|---|---|---|
| 测试1 | 7/16 → **11/16** | 4/4 | 18/24 → 19/24 |
| 测试2 | 44/50 → **47/50** | — | 19/30 → 18/30 |
| 测试3 | 14/20 → 14/20 | 4/4 | 13/20 → 13/20 |
| 测试4 | 21/30 → **26/30** | 5/5 | 50/55 → 51/55 |

   客观合计 86/116→**98/116**；价格 13/13 逐分不变。⚠️ 12-05 的 PYYW/2N2H/534P/0TBG 项目及 run253-267 已随重导入换代**删除**；验收用现存项目 DX2C/TKYF/07EI/1KJP，测试4 挂包 39（v1 同名不同码 c40-c61，映射按条款名重指；价格 5/5 逐分对齐=包语义兼容试金石通过）。
7. **残留**：速腾 c15 −2（电子与智能化/音视频等级在纯扫描图，待 VL 等级恢复）；测试4 c42 咏数/中科 −2（云平台专项材料识别）；c54 中科/邮电 +2/+1.49（包 39 v1 参数无证书门槛语义，非代码回归）；测试2 c16 集服 +3、c24 西川 −1 为历史遗留（旧 gap 同值）；P2-2-D（no_facts+vl_rescore 补强）与 P3（收窄版）未做。

### 2.27 测试5 run261 对齐批次（批A-E，2026-12-08/09，run262 + run268-272 验收）

> 测试5（PRJ-20261207-WMAK 卷包系统维护，包 79 冻结码 c14-c31，4 家）run261 基线：客观 16/28、价格 4/4、主观 23/40。批A-D（`c4c5aef`/`c3afc68`/`66bcbd8`，12-08）+ 批E（`d6ed899`…`0545472`，12-08/09）六路修复；`eval_test12.py` 扩 `--tests 5`（包 79 码 ↔ 人工 24 行名称映射）。全量 **2167 passed**。

1. **批A 读取恢复链**（run261 成都 413 页/恒朴 95 页整册扫描恢复不过）：A1 同投标人同 sha256 文档去重；A2 ocr_attempted 跨格持久化 + OCR 磁盘缓存命中不计预算；A3 索引指针窗口页无条件入恢复序列；A4 OCR 上限自适应（后由 E1 修阈值）；A5 终态文案分叉「恢复预算未覆盖 N 页」vs「已尝试 M 页仍未识别」；A6 视觉观察 schema 单条容错（丢弃留痕，无图捏造仍硬失败）；B3 幻影人名防线（证明材料套话「姓名及相关服务」不再当人名，中文功能字头人名一律拒绝）。
2. **批B 客观档位**：B0 确定性行跳过全部校准（calibrate 按 score_type 选行把 R0 value_tier 档值 3.00 改写成 3.42——「final_score 仅确定性引擎/人工三处能写」不变式）；B1 规则句排除 + 规则主语加权（细则档位句抄回不进候选）；B3 严格措辞触发语扩「不能提供有效证明」变体；B4 c24 案例计数绑定项目负责人本人 + **规则门控**实施经验过滤（细则点名「实施经验」才过滤，运维类不计；c28「（技术负责人除外）」角色排除 + N 名及以上门槛按人数判定，旧逐人加分把技术负责人/幻影名计入）。
3. **批C+D 主观档位锚/测试5 验收通道**：C2 `tier_levels_from_text` 细则散文档位「…（得N 分）/（得X-Y 分）」生成档位锚注入 levels_text（只读细则原文、≥2 档、no-fitting）；C1 checklist 同名开头子项取前两分句消歧；D `eval_test12.py --tests 5`。
4. **批E（run262 归因二轮，12-08/09）**：
   - **E1 OCR 上限覆盖式自适应**：旧触发线 `unreadable_n>200` 挡住 187 页洪流——cap 停 80、107 页永远轮不到（fallback 审计实证）；改缺口超基线即按缺口补齐、最高 200（`_recovery_ocr_cap` 纯函数 + 四向单测）。
   - **E2 取值语境二修**：①PDF 软换行「承诺远\n程服务团队」被句界切断丢「承诺/远程」语境（`_clause_window` 折行拼回、软换行不作句界）；②主语词池「驻厂/驻场」触发词把「驻厂工程师15 分钟内到达现场」应急流程句抬成主语承诺压过承诺函 7 小时（主语池只留承诺主语族）；③补：评标表列把档位句打断成「得 2   服务承诺   分」绕过规则句排除，判据收严为「得+数字」即细则引文（离线预验四家 c30：云锦 7→1=人工、中科 4→4=人工、德勤 8→0=人工）。
   - **E3 档位锚扩裸分句**：「…且具备3 年及以上…，得2 分」无括注档位表（c25 项目技术负责人）此前漏进档位锚，补 `「，得N 分」` 形态（计数语「每提供一个案例得1.5分」不入表，≥2 档且分值互异）。
   - **测试工程**：契约测试锁 1 路并发修批次线程池抢共享 mock 应答的 flake（test_long_count/test_synthesis_cannot_invent 间歇互换失败）。
5. **冻结基线漂移审计**（批A-D 共享代码面在旧输入复放上的变化，逐格核对人工）：test12/T4 复放 c15/c28/c24 多格**朝人工方向**（科通 c15 0.5→2.5=人工、安保/科通 c28 →3=人工、咏数 c15 0→2=人工、中科 c28 1→0=人工）；唯 T4 恒朴 c24 2→1 与人工 2.0 分歧——细则「项目负责人具有…信息系统项目**实施经验**」点名实施，B4 过滤运维类是规则忠实，人工宽计案例（口径留痕待裁）。基线已重冻结（`*_pre_abcd_20261207.*` 归档）。
6. **验收**（终态代码 `f2940f3`，run273-277 全量五项目；批A-D 后 run262 供对照）：

| 测试 | 客观（批一→批A-D→批E→终态） | 价格 | 主观（批一→终态） | 结论 |
|---|---|---|---|---|
| 测试5（主目标） | 16/28 → 18 → 19 → **20/28** | 4/4 | 23/40 → 22/40 | c30 云锦 4→1=人工、c27 中科 1→3=人工（E1b 恢复深化） |
| 测试1 | 11/16 → 11/16 | 4/4 | 19/24 → 19/24 | 零回归 ✓ |
| 测试2 | 47/50 → 47/50 | — | 18/30 → 21/30 | 主观 +3（E3 档位锚） |
| 测试3 | 14/20 → 13/20 | 4/4 | 13/20 → 13/20 | c28 用友 execution_incomplete（瞬态待复核）+ 云锦/航天 c28 洪流恢复深度 |
| 测试4 | 26/30 → 26/30 | 5/5 | 51/55 → 50/55 | 零回归 ✓ |

   价格 13/13 逐分不变。**口径残差两项待用户裁决**：①测试5 c30 恒朴 AI 4 vs 人工 0（人工零分注记写「第239页，承诺8小时内到达现场」——专家读的是应急服务段「高级技术人员 8 小时」行，把末行细则原句「重大故障→远程服务团队 4 小时」当规则回文；云锦/中科/德勤三家与人工完全一致）；②测试4 c24 恒朴 AI 1 vs 人工 2（细则「…信息系统项目**实施经验**」点名实施，B4 过滤运维类是规则忠实且 T5 同规则 3 家全对；人工把运维类项目计入）。
7. **下一批目标（已定位未实施）**：整册扫描洪流的**每家一次过**恢复——现状每格切片尝试（云锦 c28 168 页洪流仅 56 页入列），预算记账与目标页选择分离导致材料页漏网；E1b 只放宽预算闸，洪流全册 OCR 一遍（跨格共享）是 run212 恢复链的下一层。

### 2.28 测试1/2/3 与人工不一致：九类根因 + 口径拍板（2026-12-09，run1/2/3 实证）

> 用户报测试1 run1、测试2 run2、测试3 run3 与人工评审严重不一致，且**人工高分公司因材料无法处理被给 0 分被明显压低、低分公司不受影响**；界面反复出现「材料完整度与描述兜底（终态已定分）…按已见材料与描述计 0.00 分」。取证：5 簇调查 + 2 簇对抗复核（`_scratch/run123/forensics/`），逐格差距表 `_scratch/run123/gap_table.md`，**执行方案 `docs/执行方案-20261209-读取与口径.md`**（批次一透明化→批次二读取与定位→批次三口径与送审）。

**用户 2026-12-09 逐条拍板（取代部分旧口径）**：

1. **读不全才宽，读全了就严**（核心）：存在未核验扫描页 → 按已见材料与描述计分并标注「未读原件」**不给 0**；页都读全了仍查无细则点名证明 → 按细则「不全不得分」计 **0**。取代 11-30 R1 一律宽与 12-05 一律严。
2. **名称配对宽容**：同一案例合同/发票/验收关键词能对上即算同一项目，只剔明显不符（云锦 c18 不再因「2022-2024年RFID」vs「2023年RFID」被剔）。
3. **接受变慢把证明页读全**：导入期只 OCR 证明类页 + **自动回退**（定位到证明页 <10 页或某格候选为空 → 回退该投标人全部扫描页），并发 12。推翻 11-19「每家最多几分钟」速度约束（[[run129]] R42）。
4. 五年工作经验证明**先 OCR 重跑再定**（暂保持「只认负责人表单/简历/社保」）。
5. **移除读缺降档提示**「主观分按较低档给分」。
6. 判定格（签章/授权）读不全**改判存疑**，不判通过。
7. **删除跨项目偏差校准层 + 偏差表**（红线：`scripts/build_multi_project_dataset.py` 读 `测试N.json` 的 `manual.items` 人工分建表）；同项横向校准层一并删除。
8. 价格基准价维持现状（无效标仍进基准）。
9. 验收口径改「**客观逐格对齐 + 口径差单列**」，名次与人工一致、主观 |Δ|≤1 不翻档。

**九类根因（实测影响）**：①「确认缺失」文字层短路跳过全部视觉核验（诚道 c12 −3）；②扫描页页脚「第N页」被当目录，**347 页**被排除出恢复 OCR/视觉（`material_index/rules.py` `is_toc_page` `_TOC_FRAC=0.4`）；③每家恢复 OCR 上限被 `.env` 显式锁 80，E1 自适应失效（龙即 c20 **222 页**未尝试，−3）；④**收口覆盖已产出结论**（致成 c19 已算出 2.00 被覆盖成 0）；⑤直评允许 `confirmed_absent` 直接 0、无覆盖守卫（派克 c23 −4、航天 c23 −6，占测试3 主观绝对误差约一半）；⑥读缺提示无条件降档全项目主观格（速腾 6 格 −5.09）；⑦跨项目偏差表统一减常数（测试1 每家 −2.21、测试3 约 −2.2）；⑧确定性计数把 LLM 的 `fail` 改写成 `pass`（致成 c20 **+6**，测试1 排名翻转最大单因）；⑨UI「相关原页」实为送审页、真实技术原因不展示（用户投诉 3 直接来源）。

**批次一已落地（本次提交）**：

- **F-1/F-2 两层校准移除**：`calibrate_objective_scores`（跨项目偏差）与 `calibrate_subjective_scores`（同项横向，实测格级位移 ≤0.06 但覆写 `ai_suggested_score`）连同 `_is_deterministic_row` 守卫、`config` 三个开关、`data/calibration/multi_project_bias.json`、`scripts/build_multi_project_dataset.py` 全部删除。二者都在评分落库后改写 `final_score`，违反「final_score 只有确定性引擎/人工确认/人工改分三处能写」不变式；偏差表还读人工答案，违反禁止拟合红线。禁词扫描测试 `test_no_posthoc_score_calibration` 6 项锁死不被重新引入。
- **C-1 收口不覆盖已产出结论**：收口按 `completed_keys`（经 `_valid_cell` 校验）选格，把已产出但未过校验的结论覆盖成 `closure_sealed` 终态 0（注释写的却是「从未产出结果的格」）。新增 `_has_produced_outcome` / `_produced_outcome_keys`，收口只补「从未产出结果」的格。
- **C-1b `_valid_cell` 的 `evidence` 分支补确定性轨迹**（致成 c19 的**完整因果**）：该分支原本一律要求至少一条已核验引文，而致成 c19 由确定性计数引擎逐案例核验得 2.00（`calculation` 有完整推导）但案例是「仅见描述未见原件」型、无逐字引文 → 判「未完成」→ 收口覆盖。要求计数格必须有逐字引文是**范畴错误**：确定性计数的依据是材料清点与细则档位，不是引文。现改为「已核验引文 **或**（已定分 + 确定性计算轨迹）」；纯 LLM 叙述无据仍判未完成（防幻觉闸门保持不变）。
- **C-2 收口不删证据引文**：`_persist_cell` 先 `delete(EvidenceCitation…created_by != human)` 再写 fallback，致成 c19 的引文被清零、审计链断裂（run1 其它格仍有 151 条可对照）。`closure_sealed` 封格改为不动已有证据。
- **C-3 收口原因透出**：新增 `reason_code=closure_sealed`，不再落 `execution_incomplete` 并标注「技术故障」——实测 runs 1/3 仅 3 次已重试成功的超时，无任何故障，「技术故障」是默认文案误导。`technical_note` 改写真实原因。
- **D-1/D-2 显示层**：`material_review_pending` 补 `reason_code`/`unreadable_page_count`/`ocr_attempted`/`ocr_unattempted`；UI 区分「材料未读完」与「确实缺件」两种 0 分、展示真实读取情况（`fallback.reason`）、把「相关原页」改为**已核验证据页**与**送视觉复核 N 页**分列、注明「所需材料」取自细则文本非已核实缺失清单。

**推算效果（按已定口径）**：测试1/3 四家名次全部转正（龙即≈93.5 > 致成≈86.8 > 诚道≈84.8 > 先进≈76.1；云锦≈94.4 > 用友≈91.6），测试2 速腾 ≈84.7（人工 86.51，现第4→第2）。**已知残留**：测试2 有效投标人中安保与西川仍互换（人工差 0.39、我们差 1.8，主因价格分 ±2.2）——维持价格口径的代价，不修不拟合。

**运维**：①取证期 `docker exec printenv` 把 `BID_EVAL_LLM_API_KEY`/`BID_EVAL_VISION_API_KEY` 明文打进日志，**需轮换**；②扫描页文本写入会改 `parsed_pages_sha256` → **必须重解析 + 新建运行**，run1/2/3 不能续跑；③`_scratch/run123/forensics/` 的取证脚本在 `backend/app/__pycache__` 留下 12 个 `.pyc`（未删，删除同属写操作）。

**本轮不修（挂起）**：授权书落款日期 2099-12-31/2047-05-24 的核验；无效标剔出基准价；run1/2/3 存量 3 格显式重算（新建运行自然重算）。

**F-3 第三层校准一并移除（2026-12-09 用户拍板「删」）**：`data/calibration/default.json` 的 `subjective_models` 是 **ridge 回归拟合系数**（`standardized_pairwise_ridge`、15 样本、`source_runs: [175,176,177]`、拟合脚本不在仓库），套在主观分子项合计上，属评分后第三层改写。实测 runs 1-3 触发 0 次（子项签名 `["1","1","2","2","2","1"]` 不匹配，休眠），但与另两层同类、拟合目标无从考证，一并删除。保留 `scale_text`（纯文字评分标尺 0/25/50/75/100% 档位描述，注入 prompt 用，**不改任何分数**）。连同 `_calibrate_subjective_total`/`_legacy_subjective_calibration`/`_subjective_calibration_features`/`_model_maxima_match` 及 `calibration_profile().subjective_models` 一并移除；删旧 `test_subjective_subitem_calibration` 里 5 项校准测试（含 `test_test6_subitem_calibration_meets_manual_tolerance`——**直接断言校准后与人工分的容差，属对答案拟合**），改为禁词扫描。三层评分后校准至此**全部清零**。

**批次二/三未做**：读取与定位（A-1~A-7、L-1~L-5）、口径与送审（S-1~S-3、B-1~B-4、E-1 .doc），见执行方案。

### 2.29 规则编译链路加固批次一（2026-12-09，P0-1…P0-7，西奥001 实证）

> 西奥001（151 页、评分表无表头）编译只出 71 分、否决项静默丢失、价格公式被确定性层改写。执行方案 `docs/执行方案-编译加固-20261209.md`，证据快照 `_scratch/xiao001/`。四层根因（两轮真实编译+线上对照实证）：①30k 关键词选段把 p45-47 挤掉（29 分，TOTAL 71 与入选分精确吻合）；②类别回扫命中 p44 表格折行残片「置报价评分标」（含「报价评分」）→ 两条技术项误归 price，副作用 PRICE_WEIGHT_RANGE 报 4.50（旧口径取价格类第一条）；③`enrich_extracted` 无条件覆盖，把模型正确的 deviation_deduct+average_trimmed 改成 benchmark_ratio+average（仅 warn）；④分块返回字面 `{"criteria": []}` 无任何告警，9 条否决项静默丢失而 TOTAL 只统计计分项查不出（分块边界探针：营业执照@10898∈块1/4、委托代理人@13278∈块2/4）。

**批次一七提交（验收全量绿，2026-12-09 实测 2207 passed，`--deselect tests/test_rar_intake.py` 排除 RAR 环境债）**：

- **P0-1**（`93e6e07`）评分章强制入选（第X章结构识别，不参与 30k 关键词竞争）+ 保护区间改章级锚定（弃「末次出现」）+ 丢页 `COVERAGE_WARN`；
- **P0-2**（`7c45c6d`）评分相关块抽空 → 强调重试一次（提示词变化绕开 LLM 磁盘缓存），仍空落 `EXTRACTION_EMPTY`；
- **P0-3**（`f748893`）回扫候选 = 整行 + 首空格段（因素名与明细空格拼接的超长行）+ 相邻短行折行合并，遇章节编号行止扫（不跨分部借标题）；
- **P0-4**（`09a85d8`）价格措辞通用解析：「每增/减 X% 扣 Y 分」双向、「去掉六分之一…最低价和相同家数最高价」→ average_trimmed + trim_ratio=1/N（中文数字家数门槛）、「最高报价即为评标基准价」→ highest（间隙 30 字容单元格交错）；按条目名回查 2.2.2 基准句并入 `_price_source` 供冻结前仲裁；强截尾信号解析不出时禁止降级 average；
- **P0-5**（`d168633`）`enrich_extracted` 只补缺不覆盖（`BID_EVAL_ENRICH_FILL_ONLY` 默认开、置 0 回退）；窗口解析冲突留 `_label_mismatch` 交 `PRICE_FORMULA_SOURCE_MISMATCH` 人工裁决，**名称回查的基准句（本条目名下明示定义）仍权威覆盖**；
- **P0-6**（`c76d5cb`）分部声明正则括号可选（「（1）技术部分10 分」形态）+ 0 分声明跳过 + 扫描限评分章文本；新增 `VETO_ITEMS_MISSING`（文档有资格/否决内容而包内零否决零资格）；`PRICE_WEIGHT_RANGE` 改价格类**公式项合计**；
- **P0-7**（`dc0e1d7`）引擎 `highest` 基准法 + strict 白名单（此前非 strict 路径会静默落平均值）。

**西奥001 run3 真实编译验收**：TOTAL 71→**100**、否决 0→**27**、p45-47 回补（forced=42-52、dropped_scoring=∅）、更新实施方案/安全环保=technical、电梯报价 deviation_deduct+average_trimmed+0.5/0.25、旧电梯 **highest**+0.5（模型 average → 名称回查归一并留痕）、EXTRACTION_EMPTY（块1/4、2/4 重试后仍空）与价格权重合计 65 告警均生效。残余（非本批次范围）：业绩/安装供货期/电梯性能的类别桶仍靠模型自报（p46/47 页内无可回扫标题，待批次三骨架对账）；LEVEL_OVERLAP×12 为原文档位「（不含）」边界设计行为。**未部署**；批次二 P1-1（报价字段告警）、批次三 P2（无表头骨架+闭合对账）未做。

### 2.30 批次二：读取与定位（2026-12-09，run1/2/3 实证）

> 承 2.28 的执行方案 `docs/执行方案-20261209-读取与口径.md` 批次二（读取与定位，收益最大）。全量 **2220 passed**。

1. **A-2 确认缺失短路**（诚道 c12 −3，真闸门比方案写的深一层）：`confirmed_absent` 不是 `vl_rescore` 那处给的，而是 **`score_count` 对任何 0 分都标 `confirmed_absent`**（`objective.py:1394/1497/1528`）经 `_wrap` 原样透传——它只看得见文字页。修法：在 `rescore_from_merged_facts` 唯一出口统一降级（`_suppress_confirmed_absence`），证书格与人员格全覆盖。判据 `_has_unverified_scan_pages` 三类算「看不见」：①`unreadable`/`requires_vision`/`scan_unverified` 标记；②`supplemented` 补读回写页（OCR 可能漏识材料标题，run245 西川 c16）；③文字层只剩页码/页眉且未 OCR 的图片型页。**两种算看得见**：`source=ocr` 已出字（测试6 浩鲸 c44 夹具 p66/76/91 是 OCR 读出的证书页）；`pages` 为空（VL 逐页观察后报「未提供」的路径）。
2. **L-1 目录误判**（347 页被排除出恢复 OCR/视觉）：`is_toc_page` 收紧为三条**同时**满足——非空行 ≥5、点线+页码强判据 ≥2、命中占比 ≥0.4。单行页不可能是目录；「详见N」「见投标文件」只是交叉引用不足以定性（诚道 p211「5.案例证明」即由这两支误判）。新增 `test_toc_detection` 6 项（含反向桩：真目录页仍须判出）。
3. **A-3 OCR 上限**：`BID_EVAL_RECOVERY_OCR_MAX_PAGES_PER_BIDDER` 由**硬上限**改为**下限**，缺口按需补齐、不设人为顶（`.env` 显式配 80 曾把 E1 自适应整个架空，龙即 c20 222 页永远轮不到）。
4. **A-5 预算文案**：把「被噪声规则排除」「已尝试」「真·预算缺口」分开计数——旧文案「恢复预算未覆盖 N 页」把被目录规则排掉的页算成预算缺口（诚道 c12 显示 161 页、**真实缺口 0 页**；云锦 c26 显示 112 页、真实缺口 3 页），照它去「加预算」是白花钱。
5. **L-2～L-5 定位层**：L-2 平局候选全部进窗口（派克 c23 丢 4 分）；L-3 「（172-」+序号+「173）页」拼回（航天 c24）；L-4 关键词归一 `、/与/和` + 换行切断（龙即 c16 −1.1、速腾 c19 −1.65）——**按语段计数而非整短语**（正文写「故障响应流程」「重大故障应急预案」，不含索引里的合并短语，整短语匹配判 0 命中）；L-5 窗口按细则关键词命中度排序后截断，不按页码顺序（运行1 有 72 页可读指针页没送审）。
6. **A-1 证明类页 OCR**（用户拍板「只 OCR 证明类页 + 自动回退」）：`_ocr_priority` 原按**本页文字层**匹配关键词——扫描页文字层只剩「第45页」，优先级规则在最需要它的地方失效。改为本页命中 → 0、**邻页（±2）命中** → 1（合同/发票/验收成组出现，邻页标题足以定性）；证明类页**不受页数上限截断**（下限语义，与 A-3 一致）；定位到证明类页 <10 页 → 判定位层不可靠，自动回退整册扫描页 OCR。OCR 并发硬顶 8→24（服务器 8 个 paddle 实例，运维可调 12）。
7. **A-7 计时口径**：`ocr_network_ms` 此前 finally 里无论成败都累加，而分母只取「成功新写缓存」条数——「6.4 秒/页」是混口径比值。改为成功/失败分开计时（`ocr_success_ms`/`ocr_failed_ms` + attempts）。
8. **A-4 视觉复核预算**：每格 3→**5** 批（24→40 页/格）、每家 60→100 次（用户拍板接受视觉调用成本）。

**两项推迟（不修，理由留痕）**：
- **A-6 计费竞态**：`_RESCUE_CACHE_HITS` 全局计数器差值计费，并发下他格缓存命中被算入本次。A-3 之后预算是**下限**语义、超计费被文档缺口自然封顶，影响已很小；修法需把计数器贯通 4 层调用链（`_supplement_pages`→`ocr_pages_text`→`_ocr_page`→`_rescue_ocr_text`），不宜赶。
- **A-4 选页启发式（「人员」关键词粒度）**：`material_locator` 的 `("人员","personnel")` 是纯子串规则，任何提到「服务人员承诺」「驻场人员配置」的页都被拉进人员窗口——云锦 c26 那 9 个非证据页（p276/p313/p173/p208-212/p216）正是这么来的，**不是 toc 标签**（一度改错方向被 `test_maybe_vl_rescue_material_pages_first` 挡回）。要区分「标题主体」与「修饰语」得看结构上下文，属会碰「已对齐格冻结」红线的启发式调整；批次 3→5 已覆盖大部分缺口，先拿真实运行验证再动。

**部署前置**（批次二上线必须做）：服务器 `.env` 打开 `BID_EVAL_OCR=1`、提高 `BID_EVAL_OCR_MAX_PAGES`、`BID_EVAL_OCR_PAGE_CONCURRENCY`/`BID_EVAL_PADDLE_OCR_CONCURRENCY` 调到 12、`BID_EVAL_RECOVERY_OCR_MAX_PAGES_PER_BIDDER` 改为下限语义、`BID_EVAL_VL_FALLBACK_MAX_PER_CELL=5`、`..._PER_BIDDER=100`；**必须重解析**测试1/2/3（扫描页文本写入改 `parsed_pages_sha256`，旧 run 不能续跑）。

### 2.31 表外声明段全额重复裁剪（2026-12-10，测试1 Σ=150 实证）

用户报测试1 招标文件解析（PRJ-20261210-5IQO，99 页 degraded）价格分重复、总分 150：「3、报价部分（50 分）」横跨 p98-99 的**一个**声明段被 LLM 拆成两条各独占 50 分的条目（c33「报价部分」引段首评审因素句、c34「商务报价得分」引计价公式段，`source_node_id` 同为 `root:C12:SEC6:I5:N3`、引文分居两页）。两条都穿过既有裁剪网——**近重复兜底**（内容不同文、互不包含，`_is_near_duplicate_content` 不命中）与**同行裁剪**（表外段不在骨架表内、无行映射，`find_same_row_duplicates` 候选为空）——报价分被计两次（count 20 + formula 100 + subjective 30 = 150）。

修复（`196640a`，已部署 18200 镜像 `c98681e7`/容器 `e9255f2a`）：
- **`reconcile.find_full_claim_duplicates`**：锚定声明分值的「全额声明」裁剪——anchors=[(label, text, declared_max)]（表外台账 entry / 跨页 node），归属=引文/描述 ⊆ 段原文（≥16 归一化字）或名称含 label 核心（「报价部分」→「报价」⊆「商务报价得分」）或 source_node_id == key；候选=计分条目且 max == declared_max（「我独占这段全部分值」）；组内 ≥2 条 → 保内容更全一方（同段下描述更长=覆盖率更高，带计价公式的长描述才是可执行评分依据）。**子项拆分（20+30）与逐项计分 max ≠ 声明值天然不进候选；declared 解析不出整段不裁**（宁可留待 TOTAL_SCORE 阻断，防「计算准确性 25+口径完整性 25」合法拆分被误裁）。编译期接线在近重复兜底后、报价段生成前；保留条目仍是全额声明、段覆盖无缺口，不受 normalize ⑥b 满分硬闸约束（那道闸是防内容近重复误裁的防线，本判据锚定声明值）。
- **normalize_package ⑥c 存量自愈**：同 `source_node_id` 的 price/formula 组，node 全文 `_parse_group_total`（「（50 分）」）为锚的同款裁剪 + PriceFormula 级联（搬给保留条目或删，`get_price_formula` 取单行防双行不确定取数）。`merge_missing_fields` 补公式字段合并（反向裁剪不丢计价参数）。
- 验收：8 新用例（裁剪/保留侧顺序无关/拆分不裁/无声明值不裁/reconcile 集成 Σ=100/normalize 自愈+幂等/25+25 不裁），全量 **2235 passed**；服务器 pkg 6 自愈 Σ=150→100、公式行级联单行。

### 2.32 声明段续段归并（2026-12-10，测试4 c53 缺满分实证）

同日姊妹形态：测试4（PRJ-20261210-XW2C，智慧制造平台运维 113 页）报价段「3、报价部分（48 分）」横跨 p112-113，LLM 拆成全额条目（c52 max=48，引段首+计价规则，公式解析完整）+ **尾段切片**（c53 max=**None**，「采用直线插入法计算报价得分…」）。切片非独立计分项（评标细则的计分项必有分值声明），却触发 `MAX_SCORE_MISSING` + `PRICE_PARAMS_INCOMPLETE`（价格公式缺 max_score）双 error 阻断确认——**公式并未丢失**（在 c52 的 PriceFormula 上：deviation_deduct 0.2/0.8 + average_trimmed），报错的只是残片。2.31 的全额重复裁剪不覆盖此形态（None ≠ 48 不进候选）。

修复（`8da17dd`，已部署 18200 镜像内哈希 bc681f7a/7f74bfd2 与 HEAD 相符）：
- **`reconcile.find_claim_fragments`**：同声明段的 max=None 续段归并计划——归属口径同 2.31（source_node_id/内容⊆段原文/名称含段核心），组内**须有** max==声明值的全额条目才归并（无锚不猜分值，留 MAX_SCORE_MISSING 人工）；0 分条目是有分值声明的合法形态不算续段；有分子项（20+30）不动。
- **`merge_fragment_into`**：切片独有文本**追加**进全额条目（与 merge_missing_fields 的「缺失才补」不同——kept 描述通常只覆盖段首，追加才不丢「直线插入法/离群重算」补充评分规则），归一化后已含的不重复追加，公式字段缺失并入。
- normalize ⑥c-2 存量自愈同口径 + 与全额裁剪共用 `_cascade_formula`（PriceFormula 搬/删）。
- **坑**：`package_validations` 是「清空重写」的派生快照，但只在 `compiler.run_validations` 被调用时刷新——normalize 自愈后**必须补跑一次 `run_validations(package_id)`**，否则 UI 仍显示旧 error 记录。
- 验收：8 新用例，全量 **2243 passed**；服务器 pkg 8 自愈（c53 retired、c52 描述含尾段、公式行单行）+ run_validations 后 **errors: 0**。对照组：用户同日另一项目（PRJ-20261210-9WI4 卷包系统，报价段 50 分）单条全额条目形态本就解析完整（deviation_deduct 0.2/0.8、average_trimmed，仅 warn），无需处理。

### 2.33 声明段满分补全 + 编译落库即自愈（2026-12-10，测试6 c46 缺满分实证与三形态反复的根治）

测试6（PRJ-20261210-NGEA，烟叶平台 97 页）第三形态：报价段 node 明示「3、报价部分（**60** 分）」，LLM 抽的 c46「商务报价得分」**漏抽满分**（max=None，组内无任何有分值条目）——2.31/2.32 的「有锚才动」（全额裁剪要 max==声明值的对、续段归并要全额锚）全部绕过它，MAX_SCORE_MISSING + PRICE_PARAMS_INCOMPLETE 双 error 再现。**三形态家族至此齐了**：双全额重复（测试1，裁）/ 全额+切片（测试4，并）/ 孤立缺值（测试6，补）。**反复出现的结构性根源**：①编译期修复依赖骨架 anchors，degraded/扫描细则骨架失败即整体绕过；②normalize 确定性自愈只在 confirm/freeze 时跑——用户解析完看到的 draft 永远是未自愈的旧形态报错。

根治（`bbd7693`，已部署 18200）：
- **⑥c-3 声明段满分补全**：段内唯一计分条目（max=None 且组内无其他计分条目）+ node 明示声明值（「（N 分）」）→ 补 N。原文明示与骨架分值校正同口径，非猜分值；组内另有计分条目不补（拆分/切片走 ⑥c/⑥c-2），无声明值不补。**全类别生效**（不再限价格段——判据是 node 括号声明值+独占，与类别无关）。测试6实证：c46 补 60 后 Σ=40+60=100 自然闭合，不引出 TOTAL_SCORE。
- **compile_rules 落库即自愈**：`normalize_package` 插在 `run_validations` 之前（幂等、只改数据不改 status），校验快照基于自愈后数据——**解析完成即收敛**，用户看到的 draft 直接是干净的，不再"解析完报错、确认才修好"。
- 验收：4 新用例（60 补全/有分值兄弟不补/无声明值不补/编译钩子 normalize→validations 顺序钉住），全量 **2247 passed**；服务器 pkg 10 自愈 c46 max=60、errors=0。

### 2.34 确定性存疑计终态（2026-12-10，测试7 run11 收不了口致 failed）

测试7（PRJ-20261210-UJ49）run11 评分全落库但收口报「自动评审尚有 1 项未完成」→ `ValidationFailed` → run 置 failed（failure_policy=continue 下分数已可导出，89/90）。未完成格 = sr 1994（c8「公章、签字及授权委托书」判定格）：确定性检查得出 **concern**（「授权委托书」未识别到日期→存疑转人工），`_valid_cell` 状态白名单只认 lightweight/fallback/auto_finalized/visual/evidence 路径的 concern（run222 修复时只放行了视觉/证据），**deterministic 路径的存疑被判未完成**。这是 run123 批次「判定格读不全改判存疑，不判通过」（用户拍板 2026-12-09）与收口闸门的**联动缺口**：产出了存疑结论，闸门不认它。

修复（`a780efc`）：concern 是三态结论（通过/否决/存疑）之一，**与产出路径无关，判定格一律计完成**；`not_deeply_reviewed`（未深审非结论）维持原条件；无 reasoning 的存疑仍不计完成（防幻觉闸门不变）。`test_run222_concern_completion` 的旧口径用例（"deterministic concern 永不完成"）随拍板更新并补防幻觉用例，全量 **2248 passed**。教训：**改结论口径（判定格产存疑）时必须同步收口完成判定（_valid_cell 白名单）**——否则结论落了库、运行收不了口。

### 2.35 证书核验模块（查验线 P0+P1，2026-12-14）

用户需求：「认证认可业务信息统一验证查询」——自动输入证书编号查验、抓取结果，与评分**并行、完全独立**。参考页（dkcnas 认E云软文）调研 + 平台实测 + 机构探活三路结论：认E云 cx.cnca.cn 证书查询强制极验（`dataInterface/getCertByNo` 需 key 拿不到）、第三方 API 用户不开（太贵）、**可用路径=发证机构自有查询页**（2026 年 28 号公告法定渠道）。五家机构探活（2026-12-14）：**联合智业 A 级**（纯 GET `zscx.lianhezhiye.cn/QueryCertification.aspx?CertifcationNo=`，无验证码）、兴原 B（瑞数 JS 盾）、万泰/华亿/CQC C（登录墙/字符验证码/滑块）——后四家只出「一键查询链接」转人工，**永不打码**。

架构（与评分链零耦合，硬约束验收=engine/与两个评分服务 git diff 为空）：新表 `certificate_verifications`（两段式字段：抽取段 refresh 可写/核验段人工与 Provider 写，不建外键、刷新不删行只置 stale）→ `services/cert_verify_service.py`（清单构建复用 `material_inventory._certs_from_pages`/`maturity_certificate_details`/`certificate_numbers`——**按私有名引用不改 engine/**；编号绑定只认唯一编号，≥2 不猜空串待补录；family 路由 cmmi→not_supported 不发请求防假阴性）→ `api/cert_verify.py` 5+1 端点 → 前端新导航「证书核验」（CertVerify 页 + 回填 Modal + 一键查询链接列）。**解析挂钩**（ingest_service bid 分支收尾）try/except 调 build_cert_list，失败只记日志不影响解析。P1：`cert_verify/outguard.py`（出网白名单 `BID_EVAL_CERT_VERIFY_HOSTS` **默认空=自动查询关**、限速 5s、磁盘缓存、连败 3 熔断 10min，paddle_client 模式）+ `providers/`（base 协议三态 + uicc 适配器）+ job `verify_certificates`（逐本 advance 可取消，人工回填优先不让自动覆盖）。三态语义沿用「机器看不见≠不符合」：查无此证=verified_invalid/number_not_found（平台明确），形态认不出=unknown/parse_error 不猜；**出网闸未放行保持 pending**（没查≠查过没查到，`test_verify_job_outbound_gate_keeps_pending` 锁死）。人工回填服务端 mismatch 强制优先（查无/单位不符/过期/状态异常→强制 invalid+corrected，valid/invalid 必附截图≤5MB）。测试 2264→**2273 passed**（test_cert_verify.py 新增 25 例）。

**踩坑**：①模块级熔断状态跨测试残留（上个用例把 example.com 熔断→下个用例直接 circuit_open），照 `paddle_client.reset_probe_cache` 先例加 `outguard.reset_state()`；②强制修正后的终态是 verified_invalid，截图证据口径要同步适用（首版测试漏了截图被 422 是实现对、测试错）；③联合智业命中形态无真实样本（探活只拿到「没有找到」文案），适配器保守解析：编号+状态词齐备才定结论，否则 parse_error 降 unknown——拿到真实联合智业证书后需补一次命中实测（**已补**：2026-12-15 科通实测 3 本有效+编号反哺，见 2.36）。

**遗留**：兴原（B 级瑞数盾）headless 可行性未评估；万泰/华亿/CQC 若用户日后授权打码/滑块方案可升 A；核验结果进评分（P2）**明确不做**——用户拍板「与评分完全独立，不要有任何联系，之后有相应需求再说」。后续真案例迭代四批（机构路由/三根因/编号补齐/视觉补读）见 2.36。

### 2.36 证书核验真案例迭代四批（2026-12-15~18：机构路由/三根因/编号补齐/视觉补读）

> 承 2.35，全程真案例驱动（科通/诚道/测试1/先进数通）；与评分链零耦合不变（硬验收：engine/、scoring_service、automatic_scoring_service 的 git diff 为空）。终态全量 **2305 passed**（cert_verify 37 例）。

1. **双模式查询 + issuer 路由防假阴性**（`954316e`，2026-12-15）：UICC 双模式——有编号走 `CertifcationNo` 精查；无编号（扫描件 OCR 漏识）按企业名（`CompanyName`）取全量记录、证书族匹配反哺编号。**假阴性路由根治**：拿别家证去错机构查会得到「查无此证」→ 误判 number_not_found——现 issuer 可确认时只查对应机构（supported 短路），查无结论按发证机构确认与否分流（机构确认→number_not_found，机构不明→unknown 不猜）。
2. **天一正 BTCC adapter + 编号配对防泄漏**（`90e591c`，2026-12-15）：POST `certList.asp`（ProjregID=编号 / CAName=企业名，有效/无效两区 table 解析）。**issuer 泄漏 bug**：行级页兜底把 45 页天一正的发证机构泄漏给 47/49 页中标华信的两本证书（同册多机构）→ `_issuer_for` 三级修正：编号配对优先（O/0 归一）→ 行级页 → 全册兜底**多机构时置空**。真案例：诚道 ISO9001 实查「**注销（2026-04-19）**」真阳性落库。
3. **查询链接/编号/旧结论三根因**（`b19bf8a`，用户报「都是没有证书编码的」）：①通用查询链接误导（致成行挂天一正/兴原/万泰链接，实际致成证=华信创 174*/兴原 035* 发）→ quick_links 按 issuer 匹配置顶、认E云垫底、补华信创关键词；②OCR I/1、O/0 错位（文本 `03501231S20097R0M` vs 投标人自贴认E云 URL 参数 `certNumber=0350123IS20097R0M` 才是真编号）→ `_bind_cert_number` URL 编号优先 + 变体比对；③issuer 修正后旧 auto:uicc「查不到」结论残留 → 无 Provider 愿查则作废回 pending（superseded 留痕）——「查错/没查 ≠ 查过没查到」在结论层的三处落点。
4. **编号绑定同族页回退 + 诚实标因**（`b5d8d28`，用户报「编号也没给全」）：①首见页绑定 bug——目录/情况表先命中证书名但无编号，真编号在后扫描页 → 同族页（fam_pages）回退取号，gap 判定同走同族页；②英文 CMMI `appraisal (#64903)` 补抓；③同族去重丢空行；④无编号行诚实标因 `scan_unread`（扫描件 OCR 漏识）/ `cert_copy_missing`（**标书未附证书仅正文宣称**——龙即宣称 8 项资质只附 4 份，本身就是核验发现）。测试1 编号覆盖 8→13/21。
5. **视觉补读**（`2d0b4e6`，2026-12-18，用户拍板「加视觉」）：`scan_unread` 行走 VL 补读——同族真证书页（read_pages）渲染页图 → VISION_MODEL 网关（涉密闸门共用）→ JSON 契约抽取回填编号；只补编号不改判定，认不出保持 scan_unread 转人工**不猜**；同号已挂该投标人任意行即不回填（VL 读串页防护），开关 `BID_EVAL_CERT_VISUAL_READ`。真案例：先进数通 ISO20000/ISO27001 补出 `0122024ITSM009R1MN`/`01222IS0725R3L`（read:2 filled:2），测试1 编号覆盖 13→15/21。**两坑**：①补读页源必须用 read_pages（同族真证书页）——首见页常是「情况表」，读错页必空手（首轮 filled:0 实证）；②LLMResult 属性是 `.text` 不是 `.content`（getattr 双容错）。
6. **部署杂记**：生产不隐式建表（`32ef06a` 补 `scripts/migrate_cert_verify.py`）；混合工作区纪律——config.py 同文件混有并行会话 hunk（accuracy_enabled）时 `git diff` 切 hunk + `tr -d '\r'` + `git apply --cached` 只暂存自己的，部署取 `git show :file` index 版不夹带；docker 基础镜像偶发 429 限流重试即过。

**终态**：自动通道=联合智业+天一正两家 A 级；华信创查询后端 :444 宕机（Connection refused，对方服务故障，恢复后可低成本接入）、兴原瑞数盾 412、万泰登录墙/华亿字符验证码/CQC AJ-Captcha 滑块/中标华信无通道 → 一键链接转人工。真案例批：科通 3 本有效+编号反哺、诚道「注销」真阳性、测试1 编号覆盖 15/21（剩余行全带诚实标因，cert_copy_missing 本身是核验发现）。

## 三、技术债登记（当前已知欠账）

> 按"修复成本 × 风险"排位。每项标注触发条件（什么情况下会咬人）。

| # | 债项 | 风险 | 触发条件 |
|---|---|---|---|
| T1 | **零 CI**：全部质量靠本地全量 pytest + 手工部署 | 高——部署错版本无人拦 | 每次发版 |
| T4 | **无数据库迁移框架**（create_all + 手写 migrate_*.py） | 中——加列/改 CHECK 时手工迁移易漏环境 | 每次改表结构；纯新增表无碍 |
| T5 | **纯扫描件评标细则无确定性骨架**（find_tables 无表回退纯 LLM，质量不可控） | 中——扫描件项目精度打折 | 用户上传扫描版招标文件时 |
| T6 | **无效标无法自动识别**（document_present 永不硬否决 + 无落款日期 check 时）——11-30 政策后**只有人工确认无效标才剔基准价**（AI 存疑不剔，见 2.13-5），识别缺口的代价=人工确认前该家仍进基准价，与人工口径差 1-2 家 → 价格基准价差 ~1 分/家 | 中 | 存在无效标且人工尚未逐家确认的项目 |
| T7 | **前端价格公式编辑 UI 缺失**（PATCH price-formula 无触点，只能 API 改） | 低中——公式识别错误时无界面修 | 公式识别错的项目 |
| T8 | **复核队列 / 审计页等前端断点**（auto 模式后复核队列闲置、审计页未做） | 低——auto 模式掩盖了需求 | 切回人工模式或需要审计视图时 |
| T10 | **三档截尾价格引擎未支持**（trim_tiers 已解析留档，引擎按中间档近似，PRICE_ENGINE_APPROX warn） | 低 | 用分档截尾公式的项目 |
| T11 | **编译 params 偏差无对照审计**（2.3-20：per_item/门槛/档表与细则原文不符时静默通过） | 中——同类偏差会再出错 | 换项目重新编译细则时 |
| T12 | **扫描件业绩表 OCR 行解析未做**（B2，表解析失败走 LLM 列案例无确定性兜底） | 中——纯扫描项目业绩计数靠 LLM | 纯扫描件标书 |
| T13 | **ADR0009 发布流水缺 R22-R30**（生产 11-10 已按 R22-R30 上线，流水账停在 11-09 R21；run85 停止动作也未回写 0009） | 中——发布审计断档 | 下次发版前补录 |
| T14 | **DOCX 嵌入图片页码映射不支持**（旧版 .xls 已于 2026-11-18 补 xlrd 解析，R41；嵌图 docx 仍逐文档降级 + 缺证存疑兜底，2.8-7/8——该类附件内的材料无法核验，相关项带存疑标注、证据链不完整） | 低中——真实投标常见带图 docx | 投标人提交嵌图 docx 的项目（建议引导转分页 PDF） |
| T15 | **presence 结论"内容未核验"无专门抽核 UI**（existence 项按"有材料即给分"自动定格，页码区间只落在 detail/`presence` 审计块；样品数量档位为启发式代理） | 中——材料不对题（放错页/空扫描/答非所问）时自动分偏高且无系统化点检入口 | 需要严格内容复核的评标项目（当前靠 detail 文案 + 报告兜底清单人工点检） |
| T16 | **人工无效标的反向解除无入口**（11-30 价格政策的配套缺口）：`confirm_reject → status=rejected` 单向；`reject_ai` 只翻行级 review_status 不回写 status——人工确认无效标后若改判，status 残留 rejected → 该投标人被基准价**持续**剔除（违反"只有人工确定为无效标才能剔除"的对称语义） | 中——改判场景下基准价少一家且无人察觉 | 人工先确认无效、后又改判的项目 |

| T17 | **签章候选页不含"文字层无章词、印章仅为图片"的页**（如投标函首页）：综合结论可能要求这些页原图而失败 | 中——签章类否决项偶发技术失败（LLM 波动决定是否索取） | 印章页无文字线索的标书（run224/227 c16 实证；用户 2026-12-01 拍板暂不处理） |
| T18 | **合并后的驻厂人员配置项无人工评分锚点**：四家按规则原文判 0（缺云平台认证/业绩姓名/发票/社保），无法量化口径差 | 中——同类人数+证书项缺对照 | 需要与人工结果对照时 |
| T20 | **证书核验自动通道仅两家 A 级**（联合智业/天一正）：华信创查询后端 :444 宕机待恢复（对方服务故障）、兴原瑞数盾 412 未评估、万泰/华亿/CQC 登录墙/验证码、中标华信无通道——其余机构靠一键链接转人工查验 | 低中——人工查验占比大 | 需要全自动核验覆盖更多发证机构时（华信创恢复后可低成本接入） |

（已还清：~~T9 LLM 无磁盘缓存~~ → 2026-10-30 落地 2.4-6；~~T2 feat 未推送~~ → 2026-11-10 已推送与 origin 同步；~~T3 README 数字过期~~ → 2026-11-10 修正（测试数带实测日期、五套模板、MVP 已交付清单）；~~T19 环境性测试债 2 项~~ → 2026-12-18 实测已不复现（`test_bidder_delete` 4 例 + rotated/clipped 浮点例两文件 8 passed，全量 2305 exit 0；新债自 T20 起编号）。）

---

## 四、未来开发方向

### 4.1 近期（1-2 周）——补齐"验证闭环"

1. **run79 之后的手动验收**（最高优先级）：`eval_suite.py --ground-truth run77 --run <新id> --project PRJ-20261102-942N --validate --recompute-count`——逐项 |Δ|≤0.5、MAE≤1.5、τ≥0.9 + count 逐格 diff=0；业绩回归验收（四家「投标人业绩」恢复非零）；veto 省时验收（LLM 调用≈0、墙钟分钟级→秒级）。金标准仅验收锚，禁调参。
2. **用友 c47 案例级证明归属口径待决策**：模型严格判"吴丽君姓名必须出现在该案例的业绩证明页"（work_proof=False→0），人工按通用负责人情况表+社保宽松计入（4）。需权衡"认通用负责人情况表作佐证 vs 逐案例合同证明"——后者与先数逐案例判 0 的口径冲突。**规则口径决策，待用户拍板，非纯技术 bug。**
3. **编译 params 对照细则原文报疑点**（T11，2.3-20）：per_item/门槛/档表与 quote 不符进编译警告（不自动改、不拟合）。
4. **deploy/ 打包产物刷新到 HEAD**（推 origin 已于 11-10 完成；`deploy/` 内打包脚本与冻结清单仍停旧版本，T1 未清）。
5. **CI 最小集**（T1 起步）：GitHub Actions 跑 `pytest backend/tests -q` + `build_law_pack.py --check`（漂移护栏），PR 门禁。
6. **暂定兜底分人工复核**：run105/106 各 5-6 个显式暂定 0 分（R30 闭合产物，报告兜底清单可见）——抽样确认口径合理，异常格回补评。
7. **ADR0009 补录 R22-R30 发布记录**（T13）：生产 11-10 已按 R22-R30 上线，流水账停在 11-09 R21。
8. **presence 抽核清单**（T15）：existence 项「材料存在，内容未核验」的页码区间目前只在 detail 文案/`presence` 审计块里——汇总成报告抽核清单（或结果页按标签筛选），并评估样品数量档位的人工确认入口。

### 4.2 中期（1-2 月）——补齐"工程底座"

1. **纯扫描件评标细则解析**（T5）：OCR 表格结构重建（PaddleOCR-VL 版面输出 → 行/列还原 → 接入 scoring_skeleton）。这是"扫描件项目质量不可控"的最后一块拼图。
2. **数据库迁移框架化**（T4）：引入 Alembic（SQLAlchemy 2.0 原生配套），存量 migrate_*.py 逻辑作为 baseline revision 收编。
3. **材料分类迭代**：词表扩充（分行业）、`eval_suite` 增加"分类准确率"指标、前端分类浏览 + 人工改标签（计划已评审后置的能力）、PR4 报告留痕。
4. **无效标检测**（T6）：date_valid 落款日期 + 形式审查硬指标组合，让"有效家数"与人工口径对齐（直接影响价格基准价）。

### 4.3 远期（产品化方向）

1. **多租户与权限**：X-Actor 已真实记录，向 RBAC 演进；数据分级已有 confidential 闸门，向文件级加密/水印演进。
2. **Postgres 切换**：DATABASE_URL 已预留，配合并发 worker 水平扩展（当前 SQLite 单写者是吞吐上限）。
3. **行业模板扩充**：货物/服务/工程三套模板已有骨架，按 docs/ 里的《评分细则语料台账》（21 份招标文件普查）扩充词表与模板。
4. **kuncore 底座迁移**（长期架构决策）：LLM 网关/任务/存储已留接缝；若多产品线共用时再迁，避免过早抽象。
5. **评审过程数字化**：报告 SETTLED 链、评标委员会意见记录、异议处理——向真实评标工作流纵深。
6. **多评委委员会语义统一**：独立 AI 评委（去尾平均）与 hierarchical 证据簇两种语义已有 `committee_semantic` 标记，报告声明随语义切换——扩展为可配置评委数/多模型评委。

### 4.4 明确不做 / 谨慎

- **不做聊天机器人化**：系统定位是评审辅助，结论必须落库、可核验、可复算；一切"对话式改分"都被拒绝过。
- **不自动否决**（用户定调 + 法规要求人工确认）；**不拟合单项目答案**（红线）。
- **不引入无来源的默认值**：公式/阈值/档位一律只认原文；识别不出就阻断人工补，宁可 422 不静默算错。
- **证书核验不接评分**（P2 明确不做）：查验线与评分完全独立、并行，结果只进核验工作台（用户拍板 2026-12-14「这个和评分完全独立，不要有任何联系，之后有相应需求再说」）。

---

## 五、给新开发者的上手提示

1. **先读** README → docs/architecture.md → docs/decisions/（十六篇 ADR 0001-0016，各 2-5 分钟）。
2. **验收命令**（离线，约 3 分钟）：`python -m pytest backend/tests -q`；真实模型冒烟：`python scripts/run_e2e.py`（人工回退口径）。
3. **起服务**：backend `.venv/Scripts/python -m uvicorn app.main:app --port 8000`；frontend `npm run dev`。
4. **改评分逻辑前**：确认改的是"引擎语义"还是"判定口径"——前者动 `engine/`，后者必须以评标细则原文为依据（见 2.3-8 红线）。
5. **改数据表前**：看"三、技术债 T4"，纯新增表免费，加列/改约束要写迁移脚本 + 子进程回归测试。
6. **部署**：`bash ~/RPF-Agent/deploy/run_server.sh`（服务器侧重建容器）；更新流程见 README 部署段 + git archive tar（记得 `.gitattributes`）。
7. **每次踩坑**：修完把"现象→根因→实证"补进本文档第二节——这是本项目最值钱的资产（评分精度的全部进展都是这样攒出来的）。

---

*创建：2026-10-29 · 最近更新：2026-12-18（**证书核验视觉补读「加视觉」**——scan_unread 行（OCR 漏识编号）走 VL 补读：同族真证书页渲染页图 → VISION_MODEL 网关 → JSON 契约回填，只补编号不改判定、认不出转人工不猜、撞键限投标人级防读串页；真案例先进数通 ISO20000/27001 补出 2 号（read:2 filled:2），测试1 编号覆盖 15/21；两坑：补读页源必须用同族真证书页（首见页常是情况表，首轮 filled:0 实证）、LLMResult 属性 .text 非 .content；`2d0b4e6` 已部署 18200，测试 2305 passed，见 2.36；此前 2026-12-16/17（**编号补齐批次**——同族页回退绑定（首见页=目录/情况表 bug）/英文 CMMI 评估号/无编号诚实标因 scan_unread·cert_copy_missing（龙即宣称 8 项只附 4 份），测试1 编号覆盖 8→13/21，`b5d8d28`）；此前 2026-12-15（**双模式查询+天一正 BTCC+issuer 编号配对防泄漏**——诚道 ISO9001 实查「注销」真阳性、45 页天一正泄漏给 47/49 页中标华信修复，`954316e`/`90e591c`）；此前 2026-12-14（**查询链接/编号/旧结论三根因修**——quick_links 按 issuer 置顶/URL 编号优先 I/1 O/0 变体/旧 auto 结论 superseded 回 pending，`b19bf8a`；同日：**证书核验查验线 P0+P1 落地**——与评分零耦合、联合智业 A 级 adapter、出网闸、「没查≠查过没查到」，`b97badc`+`32ef06a`，见 2.35/2.36）；此前 2026-12-10（**确定性存疑计终态（测试7 run11 收不了口）**——判定格确定性检查出 concern（授权委托书未识别到日期），_valid_cell 白名单不认 deterministic 路径的存疑→收口报「尚有 1 项未完成」→run failed；run123「判定格改判存疑」与收口闸门联动缺口，concern 三态结论与产出路径无关一律计完成；`a780efc`，测试 2248 passed，见 2.34；同日早前：**声明段满分补全 + 编译落库即自愈（测试6 c46，三形态反复的根治）**——报价段唯一计分条目漏抽满分（node 明示「（60 分）」）第三形态，「有锚才动」裁剪/归并全部绕过；⑥c-3 按声明值补全（原文明示非猜、独占段才补、全类别）+ compile_rules 落库即调 normalize（自愈不再等 confirm，draft 直接收敛）；`bbd7693` 已部署 18200，pkg 10 自愈 c46=60 errors=0，测试 2247 passed，见 2.33；同日早前：**声明段续段归并（测试4 c53 缺满分）**——报价段被拆成全额条目+无分值尾段切片（「直线插入法…」），切片触发 MAX_SCORE_MISSING + PRICE_PARAMS_INCOMPLETE 双 error（公式并未丢，在全额条目上）；find_claim_fragments 归并切片进全额条目（文本追加不丢补充规则，无全额锚不猜分值）+ normalize ⑥c-2 自愈 + **坑：package_validations 是清空重写快照，normalize 后须补跑 run_validations 否则 UI 仍显示旧 error**；`8da17dd` 已部署 18200，pkg 8 自愈 errors=0，测试 2243 passed，见 2.32；同日早前：**表外声明段全额重复裁剪（测试1 Σ=150）**——「3、报价部分（50 分）」跨页段被 LLM 拆成两条各独占 50 分的条目，内容不同文+表外无行映射穿过既有裁剪网致报价计两次；`find_full_claim_duplicates` 锚定「（N 分）」声明值裁全额重复（保内容更全一方，拆分/无声明值不裁）+ normalize ⑥c 存量自愈 + PriceFormula 级联；`196640a` 已部署 18200（镜像 c98681e7），pkg 6 自愈 Σ=150→100；新增 8 用例，测试 2235 passed，见 2.31；此前 2026-12-05（**测试1/测试2 客观分对齐人工（run240/241）**——扫描块材料三态（页眉页脚扫描页不算可读、确认缺剔除/未核实转 VL 恢复）、c22 年限档路由（首个类似项目至投标时点，五家全对）、c15 体系认证档补全、c21/c27 承诺括注与应答索引噪声过滤、c23 驻场角色闸、c24 本人证书列优先、撤回 074d7db 的 CNCA 放宽（评审情况说明原文属先进数通非诚道）、VL 超时 180s+降半批重试；离线复放测试2 客观 c21/c22/c23/c25/c26=5/5；新增 test_scan_material_recovery 9 项，见 2.20；此前 2026-12-04（**重新导入撞来源外键修复**——清旧输入前预检评分记录（一删不删防半清）+ rule_packages/override_records 对 documents 的来源引用删前解除、同 sha256 重指新文档/异内容置空留痕（测试2 job 1261 FOREIGN KEY 实证）；测试 2059 passed，见 2.19；同日早前：**满分 Σ≠100 对账修复**——模糊覆盖抑制缺口补齐重复生成（difflib 块覆盖 0.85，只抑制不改数据）+ 同行同分/近重复裁剪留痕（截断型保内容全、对称改写保语义命名，用户拍板 2026-12-04）+ normalize 存量自愈；测试2 包 69 Σ=104 根因=LLM 改写行文本（插短语）致精确覆盖失配→缺口补齐重复生成 c32；新增 test_fuzzy_cover_dedup 7 项 + 3 个旧口径用例随拍板更新，测试 2056 passed，见 2.18；同日早前：**项目包支持 RAR 导入**——魔数分派（不信任扩展名）+ rarfile 头解析纯 Python/解压 fail-fast 确认后端 + Docker unar（源码级验证 -o - stdout 且不落盘；bsdtar 不支持 solid 不可用）+ 新错误码 RAR_UNSUPPORTED（加密包按 needs_password 给提示，-hp 头加密 infolist 静默为空的坑）+ 前端 accept=.zip,.rar；测试 2033→2045，服务器端到端验收过，`f87e225`，见 2.17；此前 2026-12-02：**run233 资格「报价超限价」跨单位误否决修复（R47）**——①限价比对单源化 compare_bid_to_limit（_check_math 委托+量级护栏）；②快审 reject 双闸（引文逐字 + 比较断言确定性复算，证伪/不可复算降级线索）；③纯限价条款确定性前置；④快审 payload 单位标注+SYSTEM_PROMPT 单位规则（PROMPT_VERSION 2026-12-02.qual-light.4）；⑤深评量级护栏+抽取层四处万元换算；回滚开关 BID_EVAL_QUICK_PRICE_RECHECK；测试8 五家真实页回放全部降级、真超限反向桩仍否决；测试基线 2033 passed，见 2.16；同日早前：**测试8 run232 客观分对齐**①c29 保修：冻结包无 engine 运行时补推 value_linear + 承诺正则认夹注/括注 + 「基线+延长」合计总额 + 应答章节窗口内取最长承诺（五家全 2 分）；②c21 业绩：表头「采购方/买方名称」族 + 索引行距 12 + 叙述式重大合同清单抽取 + 「所投产品(类目)…同类项目」类型闸（思创展医药案例剔除）+ 材料制裁改文档级供给（描述即给分、核验只是辅助，先进数通全篇无发票的严格口径保留）→ 离线复放 2/4/4/4/0 对齐人工；③c22 认证：环境/职业健康中文键 + 章节标题式证书页（执锐 2→3）；测试基线 2013 passed，见 2.15；此前 2026-12-01：**run221~run228 八格技术失败修复链 + 驻厂三重复合并**——①准入改校准 token 估算（字节上界仅审计）、直接主观超限改无损拆批；②签章视觉覆盖分层（单次 48 页、已渲染不重复、结构化页号交补评轮）；③续跑下视觉升级不再提前终结；④视觉/证据"存疑"计为终态、不被 closure 覆盖；⑤索引指针窗口（反向页码修复、字间空格容忍）与团队表证书页选入直评；⑥单人证书分档不再走逐人统计；⑦主观直评的读取/材料证据缺口只标注不阻塞；⑧驻厂三重复合并为一条主观项（规则包 v3，包 68 已冻结）；run228 八格全部正常、技术失败 0、计分格无缺分，测试基线 1997 passed / 2 known env failures，见 1.1/1.5/2.14；此前 2026-11-30：R47 评分精度三修 + 价格基准价政策——①closure 覆盖已定格评分根因定案（`_persist_cell` 元数据漏带 auto_finalized → `_valid_cell` 警告闸判未完成 → closure 把真实分覆盖成通用 0；run205/206 同包同材料逐格一致=确定性非抖动，18 分翻转主因）；②P0-A「暂定分+保留续跑」落地（暂定分=确定性小计→否则 0、计入总分直接排名、is_final 与 resumable 解耦、崩溃模型小计只入审计、自动重试≤2 次，`0165c5e`）；③P0-B c43 三件套严口径（生产回滚开关 `BID_EVAL_CASE_UNVERIFIED_COUNT=1` 被打开+「已提供原页清 missing」两处放宽分支删除+三态诚实化，`cf1a50c`）；④P1 c48 案例计数路由修复（误进年限档引擎空表锁 confirmed_absent 0）+绑定缺口不锁死（`cf1a50c`）；⑤价格基准价只认人工确认无效标、资格信号一律不剔除（浩鲸存疑被剔→5 家基准错成 4 家→价格分 −1.3；`64454e8`；run209 价格 **5/5 逐分一致 MAE 0**、总分 MAE 3.24→2.69、逐项 MAE 0.575 历史最好、排名前三一致），见 1.5 R47/2.13，测试基线 1918 passed；此前 11-25~27 批次（strict-unverified 收口/重复计分项隐藏/12 项目实时回归与校准等）由并行会话完成、待各自补录；此前 11-24：R45/R46 价格类误否决修复——测试2/6 实证"投标报价不得超过最高限价"误否决三层根因：分项合计裸"合计"行抽错（抽到标书其它表格）→ _check_math 无条件三查归因错（算术冲突挂到限价条款）→ 轻量"建议否决"被假矛盾引爆；R45 抽取锚定（章节锚点/歧义不猜/限价护栏/万元换算/0.01容差）+ 条款原文范围过滤（限价条款只比限价、明文涉及算术才查一致、缺输入 pass+待核对不虚称，BID_EVAL_MATH_SCOPE_FILTER 可回退）；R46 限价原文确定性解析（总价/分年度/单价型/☑含税口径）三层取数冲突以原文为准 + 税口径不对称停比双盲照比 + max_yuan/max_amount_yuan 键归一 + auto_judge 禁"宁严勿纵"，见 1.5/2.12；此前 11-23：R44 资格审查二值化 ADR0017——"全是存疑"通货膨胀根治：二值否决点筛查（通过=未见确定性否决点/存疑=建议否决需人工确认）、缺证据/看不见/核验不过绝不否决、needs_human_check 待人工核对注记、schema 2→3 旧显示分流、快审预算 8000→24000，见 1.5/2.11；此前 11-19：R41 解析上限事故修复——run129 主标书 160-426MB 撞 200MB 解析上限致 11 家技术分全 0：解析/上传限额解耦 4GB + xlrd .xls + 逐页心跳 + 僵尸置 failed + 解析健康度告警 + 解析中禁发评分，见 1.5/2.1-8；R42 扫描件标签模式与提速——run137 逐格补检 OCR 2.8 万次 10 小时教训：BID_EVAL_OCR/BID_EVAL_SCORING_OCR=0 扫描件只打标签 + OCR 页并行材料优先 + 并发硬顶 8→32 可配 + SQLite 池/锁重试，11 家 721 秒=1.1 分钟/家，见 1.5/2.4-15/2.4-16；R43 材料存在性评分——run144 44 格全 0（扫描页纯文本只剩页眉被误判"未提供"/no_facts）：engine/presence.py 索引/目录定位+页级图像信号零 LLM/OCR 三态出分 + 索引指针折行修复 + confirmed_absent 折 0 防线 + _valid_cell 未定分白名单 + 样品数量档位，run149 验收 565 秒 44/44 deterministic、no_facts 归零、总分每家 +6，见 1.1 材料存在性/2.10；此前 11-18：R38 评标细则抽取确定性归正 ADR0014（见 2.6-6）、R39 确定性事实源证据闸门 ADR0015（见 2.9）、R40 片段覆盖对账 ADR0016（见 2.6-7）、R37 项目包上传三连修（见 2.4-14）；11-16：R31 资格三态化 ADR0013 + R32 价格门槛读数修复 + R33 偏离表计数防目录中毒；11-10 同步至 R30：资格轻量化 ADR0011、全量出分 ADR0012、执行器与故障续评 ADR0007/0008、围串标留空 ADR0010）*
