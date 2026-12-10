# Báo cáo Day 24 · Track 3 · Võ Hồng Lương · 2A202603839

Fork: https://github.com/luongvh2510/K5-L3B-Track3-Day24-VoHongLuong-2A202603839-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `560f7718980a14ad1e1174ac1e9eab5cafb08019` (`560f771`, thời điểm commit `2026-12-10T14:23:32+07:00` = `07:23:32Z`, trước lần chạy thí nghiệm đầu tiên `fault=0` lúc `2026-12-10T07:23:51Z`).

Cơ sở dự đoán từ cấu hình hiện tại: ở lần chạy `dev` không lỗi (`fault=0`), hệ thống thực hiện `R = 352` logical requests cho 100 case. `ResilientGateway` dùng `RetryPolicy(max_attempts=3)` (tối đa 2 lần retry cho lỗi transient 503). Với mỗi lời gọi server độc lập có xác suất lỗi `p = F`:
- Số retry kỳ vọng trên mỗi logical request là `p + p^2` (retry lần 1 khi lần gọi đầu lỗi với xác suất `p`, retry lần 2 khi 2 lần đầu cùng lỗi với xác suất `p^2`).
- Xác suất một logical request kiệt cả 3 lần thử (trở thành `GatewayError` và làm case rơi vào fallback) là `p^3`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi 503 (`p = 0`), nên toàn bộ 352 logical requests đều thành công ngay ở lần thử đầu tiên (`server_calls = requests = 352`), không cần retry và không có case fallback. |
| `fault=0.05` | ~18–19 | 0 | Với `p = 0.05`, kỳ vọng số retry là `352 × (0.05 + 0.05^2) = 352 × 0.0525 ≈ 18.5`. Xác suất một request lỗi cả 3 lần chỉ là `0.05^3 = 0.000125`, nên số request thất bại kỳ vọng trên 352 lời gọi là `0.044 ≪ 1` (xác suất có 0 fallback ≈ 95.7%). |
| `fault=0.2` | ~80–85 | 2–4 (kỳ vọng ~3) | Với `p = 0.2`, xác suất một request lỗi cả 3 lần tăng lên `0.2^3 = 0.008` (0.8%), nên trên ~352 request kỳ vọng có `352 × 0.008 ≈ 2.8` case bị fallback (khi một tool sớm như `get_order` fallback, các tool sau trong case không được gọi nên `requests` thực tế hơi giảm dưới 352). Số retry kỳ vọng ≈ `348 × (0.2 + 0.04) ≈ 83.5`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- Ở điều kiện `fault=0`: dự đoán hoàn toàn trùng khớp với thực đo (`retries = 0`, `fallback_cases = 0`, `requests = server_calls = 352`).
- Ở điều kiện `fault=0.05`: `fallback_cases = 0` khớp hoàn toàn dự đoán, nhưng `retries` thực đo là `15` — thấp hơn nhẹ khoảng dự đoán `18–19` (chênh `-3.5` so với kỳ vọng lý thuyết `18.5`). Nguyên nhân là lỗi 503 trên `day24 mock-server` được tiêm ngẫu nhiên độc lập theo phân phối Bernoulli với `p = 0.05`, độ lệch chuẩn của số retry trên 352 lời gọi vào khoảng `σ ≈ √(352 × 0.0525) ≈ 4.3`, nên `15` nằm hoàn toàn trong khoảng dao động ngẫu nhiên `±1σ`.
- Ở điều kiện `fault=0.2`: `fallback_cases = 2` nằm đúng trong khoảng dự đoán `2–4`, còn `retries = 87` hơi cao hơn cận trên dự đoán `80–85` (`+3.5` so với kỳ vọng `83.5`), vẫn nằm trong dao động ngẫu nhiên (`σ ≈ √(346 × 0.24) ≈ 9.1`). Đặc biệt, cơ chế sụt giảm `requests` đã dự đoán trước xảy ra đúng như phân tích: cả 2 case fallback (`L3A_MOCK_057` và `L3A_MOCK_078`) đều hỏng ngay tại tool đầu tiên `get_order`, bỏ qua 3 lời gọi tiếp theo ở mỗi case, làm `requests` ở điều kiện `fault=0.2` giảm đúng `6` (từ `352` xuống `346`).

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `workflow_sha`, `requests`, `server_calls`, `retries`, `failures`, `fallback_cases`; toàn bộ chạy trên cùng phiên bản `workflow_sha = 4d9f34d5d9cb` cho 100 case):

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `4d9f34d5d9cb` | 352 | 352 | 0 | 0 | 0 |
| `fault=0.05` | `4d9f34d5d9cb` | 352 | 367 | 15 | 0 | 0 |
| `fault=0.2` | `4d9f34d5d9cb` | 346 | 433 | 87 | 2 | 2 |

(Sau khi hoàn tất thí nghiệm, server được khởi động lại không tiêm lỗi và chạy `day24 run --note "final"` để đóng gói bài nộp: `requests = 352`, `server_calls = 352`, `retries = 0`, `failures = 0`, `fallback_cases = 0`.)

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?** Với `max_attempts = 3`, cơ chế retry che phủ hoàn toàn lỗi tạm thời ở điều kiện `fault=0.05` (`retries = 15`, nhưng `failures = 0` và `fallback_cases = 0`, đạt tỷ lệ hoàn tất bình thường 100/100 case ngang điều kiện `fault=0`). Khi tăng lên điều kiện `fault=0.2`, xác suất một lời gọi gặp 3 lỗi 503 liên tiếp tăng từ `0.05^3 = 0.000125` lên `0.2^3 = 0.008` (gấp 64 lần): retry vẫn cứu được phần lớn lỗi tạm thời (`retries = 87`), nhưng bắt đầu xuất hiện `failures = 2` và `fallback_cases = 2` (tỷ lệ case rơi vào fallback tăng từ `0%` ở `fault=0.05` lên `2%` ở `fault=0.2`).
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** Mỗi logical request trong `ResilientGateway` chỉ tăng `requests` thêm 1, nhưng mỗi lần retry lỗi transient lại gửi thêm một HTTP request thực tới server nên tăng `server_calls` thêm 1 (vì `cache_hits = 0` và `inflight_joins = 0` trong workflow không gọi trùng tool, ta có đẳng thức chính xác `server_calls = requests + retries`):
  - Ở điều kiện `fault=0`: `server_calls = 352` bằng đúng `requests = 352` (chênh `0` lời gọi, `+0.00%`).
  - Ở điều kiện `fault=0.05`: `server_calls = 367` lớn hơn `requests = 352` đúng `15` lời gọi (bằng `retries = 15`, tăng `+4.26%` tải gọi server).
  - Ở điều kiện `fault=0.2`: `server_calls = 433` lớn hơn `requests = 346` đúng `87` lời gọi (bằng `retries = 87`, tăng `+25.14%` tải gọi server so với `requests` cùng điều kiện, và cao hơn `81` lời gọi hay `+23.01%` so với `server_calls = 352` ở điều kiện `fault=0`).
- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?** Hai case bị fallback ở điều kiện `fault=0.2` là **`L3A_MOCK_057`** và **`L3A_MOCK_078`**, cả hai đều nhận `GatewayError(transient)` ngay tại `get_order` sau 3 lần thử (`503 service unavailable, try again`). Khi rơi vào fallback của CLI (`fallback.py`), kết luận bị hạ cấp hoàn toàn so với lần chạy `final` (`fault=0`):
  - `L3A_MOCK_057`: ở điều kiện `final` (`fault=0`) kết luận đúng là `late_delivery_logistics` (`case_status = action_required`, `recommended_refund_brl = 25.89`, `confidence = 0.95`, 4 `evidence_refs`); ở điều kiện `fault=0.2` bị đổi thành `insufficient_evidence` (`case_status = needs_investigation`, `recommended_refund_brl = 0.0`, `confidence = 0.2`, `evidence_refs = []`, `decision_code = FALLBACK_TOOL_TRANSIENT`).
  - `L3A_MOCK_078`: ở điều kiện `final` (`fault=0`) kết luận đúng là `unavailable_order_paid` (`case_status = action_required`, `recommended_refund_brl = 80.19`, `confidence = 0.95`, 4 `evidence_refs`); ở điều kiện `fault=0.2` bị đổi thành `insufficient_evidence` (`case_status = needs_investigation`, `recommended_refund_brl = 0.0`, `confidence = 0.2`, `evidence_refs = []`, `decision_code = FALLBACK_TOOL_TRANSIENT`).
  - Hệ quả: fallback giúp 98 case còn lại trong cùng lần chạy `fault=0.2` không bị dừng giữa chừng và tránh đoán bừa, nhưng bản thân 2 case fallback mất toàn bộ evidence bắt buộc và số tiền hoàn đúng nên cần chạy lại ở điều kiện `fault=0` (`final`) trước khi nộp.

## 2. Naive so với resilient (`day24 simulate`)

Kết quả chạy lệnh `day24 simulate` (11 kịch bản giả lập lỗi offline, không cần mạng):

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -             
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -             
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -             
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Một kịch bản naive crash hoặc gọi trùng, và cơ chế trong `resilience.py` sửa nó:

- **Kịch bản crash (`server_503_twice`)**: Trên đường chạy `naive`, khi `get_order` trả lỗi `503 service unavailable` ở lần gọi đầu tiên (`calls = 1`), toàn bộ phiên chạy lập tức `CRASH` bằng `RuntimeError`. Trên đường chạy `resilient`, hàm `classify()` trong `src/student_agent/resilience.py` đối chiếu chuỗi `"503"` và `"unavailable"` với `TRANSIENT_MARKERS` để phân loại thành `ErrorKind.TRANSIENT`, sau đó `_call_with_retry()` thử lại theo `RetryPolicy(max_attempts=3)` với exponential backoff + jitter (`retry = 2`, tổng `calls = 4` gồm 3 lần cho `get_order` và 1 lần cho `get_payments`), nhờ vậy case vẫn hoàn tất `OK`.
- **Kịch bản gọi trùng (`duplicate_calls`)**: Khi 3 lời gọi `get_order` chạy song song kèm 1 lời gọi tuần tự sau đó và 1 lần `get_payments`, đường `naive` đẩy đủ `calls = 5` xuống server. Đường `resilient` sinh khóa chuẩn hóa `idempotency_key(case_id, tool_name, arguments)`, gộp 2 lời gọi song song vào cùng một `asyncio.Future` trong `_inflight` (`inflight_joins`) và trả kết quả từ `_results` cache cho lời gọi tuần tự (`cache_hits`), cắt giảm từ `calls = 5` xuống còn `calls = 2` (`dedup = 3`, giảm 60% số lần gọi server ở kịch bản `duplicate_calls`).

## 3. Phân tích 3 case

Tất cả `evidence_ref`, kết luận và confidence dưới đây lấy trực tiếp từ lần chạy `final` (`fault=0`) đã đóng gói trong `submission/submission.zip`.

### 3.1 Một case `insufficient_evidence` — `L3A_MOCK_007`

- **Lời khách**: `"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"` (`channel = chat`, `customer_id = null`, `referenced_order_ids = ["17730abfa8d9d28e57620c6e99043790"]`).
- **Luồng agent & tool**:
  1. `coordinator` giao `LOOKUP_ORDER` cho `order-agent`.
  2. `order-agent` gọi `get_order(case_id="L3A_MOCK_007", order_id="17730abfa8d9d28e57620c6e99043790")`, nhận `data = {"order_id": "17730abfa8d9d28e57620c6e99043790", "found": false}` kèm warning `"entity not found in source system"`, phát `tool_result_consumed` với `ev_MOCK_spa2X8YcwFRfTCzJmla5MZNht8SZUyzp` và `handoff` mã `ORDER_NOT_FOUND`.
  3. `verifier` kiểm tra 7 invariant và phát `verification_completed` mã `PASS` với chính ref đó.
- **Kết luận & confidence**: `primary_issue = insufficient_evidence`, `case_status = needs_investigation`, `confidence = 0.3`, `affected_entities` để trống (không xác nhận thực thể không tồn tại), `responsible_parties = [{"party_type": "unknown", "party_id": null}]`, `recommended_refund_brl = 0.0`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`, trích dẫn `["ev_MOCK_spa2X8YcwFRfTCzJmla5MZNht8SZUyzp"]`.
- **Vì sao là `insufficient_evidence` chứ không phải `unsupported_claim`**: Hệ thống không có bản ghi đơn hàng nào chứng minh khách nói sai (khác với trường hợp đơn tồn tại và có bằng chứng đã giao đúng hạn); phản hồi `found=false` chỉ là bằng chứng vắng mặt dữ liệu, nên không thể kết luận bác bỏ hay hoàn tiền mà phải chuyển điều tra thủ công với confidence thấp (`0.3`).

### 3.2 Một case có `data_conflicts` — `L3A_MOCK_022`

- **Lời khách**: `"Order e6b23db78d4473c921fb9315e04b5c0f arrived 11 days late. I want compensation."` (`channel = email`, `received_at = 2017-05-19T18:30:02Z`). Lưu ý: lời khách phóng đại thành "11 days late" (thực tế hẹn `2017-05-12`, giao `2017-05-18`, trễ 6 ngày lịch).
- **Luồng agent, tool & `evidence_ref`**:
  1. `order-agent` gọi `get_order` (`ev_MOCK_c4wW6YqsXGbIa9oMbuCDskD_hm9j42vK`): `order_status = delivered`, `order_delivered_customer_date = 2017-05-17 09:30:02`, `order_estimated_delivery_date = 2017-05-12 00:00:00`.
  2. `shipment-agent` gọi `get_shipment` (`ev_MOCK_F0kOJzEQWzLDT4psYoUVaPUzj9drRCng`): `shipment_id = shp_11877dc23be99ccb`, `handed_to_carrier_at = 2017-05-04 11:36:47`, nhưng `delivered_at = 2017-05-18 18:30:02` (lệch hơn 1 ngày so với `order`) → handoff `SHIPMENT_CONFLICT_DETECTED`.
  3. `policy-agent` gọi `get_policy(topic="data_sources")` (`ev_MOCK_WOMPwcze46fNHeIFKkB8WHFWmGnY1paq`), nhận quy tắc `"Carrier tracking (shipment) is authoritative over the order record"` → ghi `policy_decided` mã `PREFER_SHIPMENT_DELIVERY_DATE` và ghi vào `data_conflicts`: `field = "delivered_at"`, `sources = ["order", "shipment"]`, `selected_source = "shipment"`, `resolution_code = "AUTHORITATIVE_SHIPMENT_TRACKING"`.
  4. Do `2017-05-18 > 2017-05-12` (so theo ngày lịch), đơn giao trễ; `order-agent` gọi `get_order_items` (`ev_MOCK_5YtESk3k7Q1re0axVY9dbP49ktAmAqaG`) thấy 2 item (`#1` và `#2`) thuộc 2 seller khác nhau (`c1d1ebb4745cc43cb6f05e9c8a705c9a` với phí ship `19.21` BRL và `cac4c8e7b1ca6252d8f20b2fc1a2e4af` với phí ship `13.44` BRL), cả hai đều có `shipping_limit_date = 2017-04-26 21:01:54`.
  5. `policy-agent` gọi `get_policy(topic="late_delivery")` (`ev_MOCK_yvd_-xKH0CYIpy_eT2NoB2TkgVsfOUB0`): vì `handed_to_carrier_at` (`2017-05-04 11:36:47`) muộn hơn `shipping_limit_date` (`2017-04-26 21:01:54`) của cả hai seller, lỗi thuộc về seller và bồi thường toàn bộ tổng `freight_value = 32.65` BRL. `verifier` kiểm đủ 5 ref và phát `PASS`.
- **Kết luận & confidence**: `primary_issue = late_delivery_seller`, `case_status = action_required`, `confidence = 0.85` (thấp hơn mức `0.95` của các case không xung đột vì có `data_conflicts` giữa `order` và `shipment`), `responsible_parties` gồm cả 2 `seller_id`, `recommended_refund_brl = 32.65` (`entity_id = e6b23db78d4473c921fb9315e04b5c0f`), `resolution_actions = ["ISSUE_FREIGHT_REFUND", "RECORD_SELLER_SLA_BREACH"]`.

### 3.3 Một case còn điểm không chắc — `L3A_MOCK_082`

- **Lời khách**: `"Where is the refund for canceled order ec07c952b2e699cd885db38a3c9362f9?"` (`channel = email`, `received_at = 2018-04-22T23:47:45Z`).
- **Luồng agent, tool & `evidence_ref`**:
  1. `order-agent` gọi `get_order` (`ev_MOCK_83UATLjMf10zXXKAd1XTg7DzlDu4-L8F`): `order_status = canceled`.
  2. `refund-agent` gọi `get_refunds` (`ev_MOCK_Ik9Rut0gMOZV7GZlCi-oM-sKibHxGUO8`): có 1 bản ghi `rf_f18a5320bea10016` (`payment_reference = pay_faa0604f1fcbbb7e`, `amount = 109.71`, `status = failed`, `failure_reason = issuer_declined`).
  3. `policy-agent` gọi `get_policy(topic="refund_sla")` (`ev_MOCK_3sRl-cD1kqIAXgiG3zrpy2B5haEMC5-2`): `"Re-issue the full refund amount; the payment provider failed it."`
  4. `verifier` xác nhận `PASS` trên cả 3 ref.
- **Kết luận & confidence**: `primary_issue = refund_failed`, `case_status = action_required`, `confidence = 0.95`, `responsible_parties = [{"party_type": "payment_provider", "party_id": null}]`, `recommended_refund_brl = 109.71` (`entity_id = rf_f18a5320bea10016`), `affected_entities.payment_references = ["pay_faa0604f1fcbbb7e"]`, `resolution_actions = ["REISSUE_FAILED_REFUND", "ESCALATE_TO_PAYMENT_PROVIDER"]`.
- **Vì sao còn điểm không chắc và hướng sửa nếu cần**: Trong quá trình khảo sát dữ liệu qua MCP ở bước đầu, đơn `ec07c952b2e699cd885db38a3c9362f9` thực chất có **2 khoản capture tách** (1 thẻ tín dụng `pay_faa0604f1fcbbb7e` = `7.32` BRL và 1 voucher `pay_a8fa907383245b2e` = `102.39` BRL, tổng `109.71` BRL), nhưng bản ghi `get_refunds` chỉ gắn mã `pay_faa0604f1fcbbb7e` cho toàn bộ khoản hoàn `109.71` BRL. Ở nhánh `refund_failed`, thiết kế hiện tại chỉ gọi 3 tool (`get_order`, `get_refunds`, `get_policy(topic="refund_sla")`) và không gọi `get_payments` (theo đúng bảng hướng dẫn `refund` + `refund_sla`), dẫn đến `affected_entities.payment_references` chỉ chứa `pay_faa0604f1fcbbb7e` mà không có `pay_a8fa907383245b2e`. Nếu tiêu chí chấm `affected_entities.payment_references` kỳ vọng liệt kê mọi capture gốc của đơn (kể cả phần voucher), case này sẽ thiếu `1` mã thanh toán; ngược lại nếu gọi thêm `1` ref `get_payments` cho mỗi case trong cả `18` case `refund_*` (tăng từ `3` lên `4` ref/case), `evidence` precision trên nhóm này sẽ giảm nếu domain `payment` không được xếp là cần thiết cho `refund_*`. Hướng xử lý về lâu dài (khi có tài liệu yêu cầu hoặc feedback public score) là tách riêng `payment_agent` cho các case `refund_failed` có tổng hoàn không khớp từng capture hoặc ghi rõ chính sách đối chiếu hoàn tiền đa phương thức (thẻ + voucher).

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần mô phỏng, hệ quả cụ thể cho kết luận của hệ thống là:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các tình huống `refund`, `duplicate_charge`, `payment_mismatch` và `data_conflicts` là dữ liệu sinh tổng hợp trên tập đơn 2016–2018 của Olist, không có trường hợp lai phức tạp (ví dụ vừa giao trễ vừa thu thừa cùng lúc, hoặc hoàn tiền một phần nhiều đợt). Do đó kết quả `day24 verify` PASS `9/9`, `352` ref khớp audit và `0` case fallback ở lần chạy `final` (`fault=0`) chỉ phản ánh tập mô phỏng này, không đồng nghĩa luật cây quyết định sẽ bao phủ hết ngoại lệ của một sàn thương mại điện tử vận hành thực tế. |
| Lời khiếu nại sinh từ mẫu câu | Tất cả 100 lời khiếu nại dùng đúng `18` mẫu câu tiếng Anh rõ ràng và `100/100` case có sẵn đúng `1` `referenced_order_ids`, nên ở cấu hình `LLM_PROVIDER` để trống, cả `100` case đều được bộ luật từ khóa (`classify_complaint_intent`) và kiểm tra trạng thái đơn đưa về một nhánh xử lý xác định (`0` fallback ở lần chạy `final`). Khi gặp tin nhắn thật đa ngôn ngữ, sai chính tả, mơ hồ hoặc nhắc nhiều đơn hàng cùng lúc, tầng định tuyến bằng từ khóa có thể chọn sai nhánh và cần LLM kèm cơ chế giải nhập nhằng thực thể (entity resolution). |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi tiêm trên `day24 mock-server` chỉ là lỗi 503 độc lập (i.i.d.) trên mạng loopback độ trễ thấp, chưa phản ánh các sự cố thực tế như sập dịch vụ kéo dài có tương quan (correlated outage), nghẽn mạng dây chuyền hay timeout sau khi server đã thực thi một phần. Vì vậy kết quả `100/100` case không fallback ở `fault=0.05` (`fallback_cases = 0`, `retries = 15`) và `98/100` case không fallback ở `fault=0.2` (`fallback_cases = 2`, `retries = 87`) chỉ đúng với mô hình lỗi tiêm local, không suy ra được hành vi ở môi trường sản xuất nơi retry thiếu circuit breaker phía client có thể gây retry storm. |
| Chấm bằng scorer so với đáp án có sẵn | Scorer tự động kiểm tra cấu trúc JSON, đối khớp mã/tập giá trị và sai số số học so với đáp án cố định, không đánh giá chất lượng giải thích cho khách hàng, mức độ thỏa đáng về trải nghiệm hay tính hợp lý của những tình huống biên (như cách xử lý hoàn tiền tách thẻ + voucher trong `L3A_MOCK_082`). Điểm chấm tự động (thang 0–100) chỉ chứng minh hệ thống tuân thủ đặc tả kỹ thuật của bài lab, chưa chứng minh sẵn sàng thay thế quy trình chăm sóc khách hàng thật. |

## 5. Ghi nhận hỗ trợ

- **AI đã dùng**:
  - **Antigravity / Gemini**: hỗ trợ rà soát cấu trúc repo, thiết kế khung multi-agent và các invariant của `VerifierAgent` trong `src/student_agent/workflow.py`, xây dựng hai bài bonus trong `advanced/`, kiểm tra schema/lint/test, chạy quy trình thí nghiệm và biên tập tài liệu `ARCHITECTURE.md` cùng báo cáo.
  - **Claude Code**: hỗ trợ rà soát độc lập bài nộp trước khi chốt (đối chiếu `runs.csv`, `outputs/`, lịch sử commit dự đoán, kiểm tra câu chữ theo tiêu chí rubric và điểm yếu biên trong `workflow.py`).
  - Toàn bộ mã nguồn trong `workflow.py`, số liệu trong `results/runs.csv` và output/trace trong `submission/submission.zip` đều được chạy, kiểm chứng trực tiếp trên máy cá nhân và hiểu rõ từng dòng logic.
- **Tài liệu đã đọc**: `README.md`, `RULES.md`, `RUBRIC.md`, `CHECKPOINTS.md`, `SUBMISSION.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `docs/READING.md`, và toàn bộ schema/chính sách trong `contracts/`.
- **Trao đổi**: Tự thực hiện bài cá nhân, không sao chép code, số liệu, `outputs/`, `runs.csv` hay báo cáo từ bất kỳ ai.

## 6. Bonus (nếu làm)

Đã hoàn thiện cả hai bài nâng cao trong thư mục `advanced/` (chi tiết cài đặt và lệnh chạy xem `advanced/README.md`), không chỉnh sửa `src/student_agent/workflow.py` hay `tests/`:

### 6.1 Bonus 1 · MCP Apps (`advanced/mcp_apps/`)

- **Triển khai**: MCP server `case-review` (`advanced/mcp_apps/server.py`) dùng `mcp.server.apps.Apps`, chỉ đọc `outputs/` và `traces/trace.jsonl`, cung cấp 4 tool: `review_case(case_id)` gắn `_meta.ui.resourceUri = "ui://case-review/review.html"`, `flag_case(case_id, reason_code)` với `_meta.ui.visibility = ["app"]` ghi idempotent vào `review/flags.jsonl`, cùng `list_cases()` và `list_flagged()`. Giao diện HTML tự chứa `advanced/mcp_apps/review.html` (MIME `text/html;profile=mcp-app`, không CDN, chỉ dùng `textContent`, kiểm `event.source === window.parent`) giao tiếp với host qua JSON-RPC `postMessage` (`ui/initialize` → `ui/notifications/initialized` → `tool-input` / `tool-result` → `tools/call` → `size-changed`).
- **Cách chạy & test**: `.\.venv\Scripts\pytest.exe -q advanced/mcp_apps/test_case_review.py` (**4/4 PASS** bằng in-process `mcp.Client`: kiểm metadata `_meta.ui`, MIME resource, phát hiện `evidence_ref` không có `tool_result_consumed`, chặn path traversal `../secrets` và `reason_code` sai chuẩn, tính idempotent của `flag_case`). Demo host: `.\.venv\Scripts\python.exe -m advanced.mcp_apps.demo_host --port 8012`.
- **Ảnh chụp demo** (đã duyệt 3 case `L3A_MOCK_007`, `L3A_MOCK_082`, `L3A_MOCK_022` và đánh dấu `L3A_MOCK_022` với mã `NEEDS_HUMAN_AUDIT` qua `flag_case`):

![MCP Apps Case Review UI](assets/mcp_apps_review.png)

### 6.2 Bonus 2 · AG-UI (`advanced/ag_ui/`)

- **Triển khai**: Web app hai khung (`advanced/ag_ui/app.py` + `advanced/ag_ui/index.html`) bọc nguyên `solve_case` bằng `ObservingGateway` (phát `TOOL_CALL_START` → `ARGS` → `END` → `RESULT` chỉ mang tóm tắt `{evidence_ref, domain, found, retries}`) và `ObservingTrace` (ghi riêng ra `traces/agui-trace.jsonl`, phát `STEP_STARTED`/`STEP_FINISHED` khớp `stepName` và `STATE_DELTA` JSON Patch `/timeline/-`). Khung chat phải trả lời câu hỏi tiếp theo trong cùng `threadId` chỉ từ `output` vừa điều tra (đi qua `llm_gateway.py` kèm rule fallback). Frontend tự parse SSE bằng `fetch` (`ReadableStream`) và áp dụng RFC 6902 JSON Patch.
- **Cách chạy & test**: `.\.venv\Scripts\pytest.exe -q advanced/ag_ui/test_ag_ui.py` (**3/3 PASS**: kiểm toàn bộ quy tắc thứ tự event AG-UI, tái tạo state từ `STATE_SNAPSHOT` + `STATE_DELTA` cho ra `status="done"` cùng đủ 5 event workflow bắt buộc, hiển thị retry, hỏi đáp cùng `threadId`, và kết thúc sạch bằng `RUN_ERROR` khi solver ném lỗi). Demo: chạy `day24 mock-server --fault-rate 0.05` cùng `.\.venv\Scripts\python.exe -m advanced.ag_ui.app --port 8013`.
- **Ảnh chụp demo** (chạy `L3A_MOCK_022` trên `mock-server --fault-rate 0.05`: tool `get_order_items` bị lỗi 503 và tự retry thành công hiển thị nhãn `RETRIED x1`, `status: done`, 79 SSE events, cùng 3 lượt chat hỏi đáp trong `thread_l3a_mock_022_50a9`):

![AG-UI Timeline and Chat UI](assets/ag_ui_timeline_chat.png)
