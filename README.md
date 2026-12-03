# 客服意图自动分拣台

客服人员将用户咨询文本输入分拣台，系统基于本地规则匹配和文本相似度计算自动预测意图分类，低置信度转人工复核，复核结果回流参与下一次匹配优化。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个种子业务模块配置（另有运行期「样本撤回回执」台账）
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/routers/withdrawal.py 样本撤回回执专用接口（幂等补发/材料核对）
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/withdrawal.py  样本撤回回执：核销派生关键词、核对独立来源
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 咨询登记 | `inquiry` | 咨询记录 | 用户编号、咨询内容、咨询渠道 |
| 意图预测 | `intent_predict` | 预测结果 | 原始咨询、预测分类、置信度分数 |
| 人工复核 | `human_review` | 复核记录 | 原预测分类、人工判定、修正原因 |
| 意图分类 | `category` | 意图类别 | 类别名称、关键词集、优先级 |
| 关键词库 | `keyword_lib` | 关键词 | 关键词、所属类别、匹配权重 |
| 相似案例 | `similar_case` | 历史案例 | 参考咨询、参考分类、相似度分值 |
| 用户反馈 | `feedback` | 反馈记录 | 关联咨询、反馈类型、反馈日期 |
| 转接路由 | `routing` | 路由规则 | 意图类别、目标坐席、转接条件 |
| 模型统计 | `model_stats` | 统计指标 | 统计日期、总预测量、准确率 |
| 批量导入 | `batch_load` | 导入批次 | 数据来源、导入数量、导入日期 |
| 坐席管理 | `agent` | 坐席信息 | 坐席姓名、技能组、在线状态 |
| 升级报送 | `escalation` | 升级记录 | 咨询编号、升级原因、当前处理 |
| 应答模板 | `template_reply` | 话术模板 | 模板名称、适用类别、话术内容 |
| 响应时效 | `sla` | 时效记录 | 咨询编号、首次响应、解决时长 |
| 质检抽样 | `quality` | 质检记录 | 被检咨询、质检标准、抽检评分 |
| 知识条目 | `knowledge` | 知识库 | 条目标题、所属分类、内容摘要 |
| 标注工具 | `label_tool` | 标注数据 | 原始文本、标注类别、标注人员 |
| 样本撤回回执 | `label_withdrawal`（运行期回执台账） | 撤回回执 | 撤回请求号、标注编号、确认时类别、核销派生关键词、同词独立来源 |
| 阈值配置 | `threshold` | 配置参数 | 参数名称、当前阈值、生效时间 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 标注撤回与样本撤回回执

标注工具的「撤回记录 / 确认撤回」动作不再只改标注状态，而是走完整的撤回状态流转
（`app/services/withdrawal.py` 的 `WithdrawalReceiptService.withdraw_label`）：

1. **生成回执**：每条撤回产生一份不可变的「样本撤回回执」（编号 `RCPT-xxxx`），
   快照原始文本与确认时类别、撤回人、原因、时间和撤回请求号。
2. **停止训练资格**：指定标注转为「已撤回」并打 `训练资格=已停止`，
   `get_training_dataset()` 与 `IntentPredictService.predict_intent()` 都不再采用它；
   原始标注记录和确认时类别始终保留可回查。
3. **核销派生关键词**：该标注经「提交标注」自动派生的词库记录（带
   `来源类型=标注派生` 与 `来源标注id` 溯源，备注含 `LABE-xxxx`）单独置为
   「已撤回 / 已核销」并回链回执；重新提交同一标注不会复活或重复生成该关键词。
4. **保留独立来源**：同文但由关键词库直接登记并确认的记录属于独立来源，
   撤回不触碰它们，下一次预测照常采用；回执同时登记「核销派生关键词」与
   「有效独立来源」两份清单，两个来源不会合并成一个删除结果。
5. **幂等补发**：同一 `撤回请求号` 重试返回原回执、不重复落账；
   首次撤回之后才生效的独立来源原样保留。无请求号的重复动作按标注幂等返回原回执。
6. **材料核对**：`predict_intent` 返回 `采用材料`（每条材料带来源类型与记录编号）
   和 `参考来源`；`WithdrawalReceiptService.reconcile_prediction` /
   `IntentPredictService.predict_and_verify` 按回执核对是否误用已撤回标注，
   并校验同文词库材料的归因是独立词库记录而非被撤回标注。确认预测时把核对结论
   固化到预测记录；已确认旧预测保存的材料快照不随后续归档回执改写。

专用接口：

```text
POST /api/label_tool/{label_id}/withdrawal   # body: {request_id?, operator?, reason?}，幂等撤回
GET  /api/label_tool/{label_id}/withdrawal   # 回查该标注最新回执
GET  /api/label_withdrawal                   # 回执台账通用列表（别名 /api/withdrawal_receipt）
GET  /api/feature/withdrawal-receipts        # 全部回执
POST /api/feature/predict-with-reconcile     # 打分 + 按回执核对采用材料
```

## 工作台使用

分类器在本机用带标签的反馈样本构建 TF-IDF 向量，按余弦相似度寻找邻近样本。样本不足或类别分数接近时转人工复核，复核记录会进入后续预测。无需模型密钥。
