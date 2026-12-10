# Báo cáo Day 24 · Track 3 · Võ Hồng Lương · 2A202603839

Fork: https://github.com/luongvh2510/K5-L3B-Track3-Day24-VoHongLuong-2A202603839-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit sau khi commit mục 0>

Cơ sở dự đoán từ cấu hình hiện tại: ở lần chạy `dev` không lỗi (`fault=0`), hệ thống thực hiện `R = 352` logical requests cho 100 case. `ResilientGateway` dùng `RetryPolicy(max_attempts=3)` (tối đa 2 lần retry cho lỗi transient 503). Với mỗi lời gọi server độc lập có xác suất lỗi `p = F`:
- Số retry kỳ vọng trên mỗi logical request là `p + p^2` (retry lần 1 khi lần gọi đầu lỗi với xác suất `p`, retry lần 2 khi 2 lần đầu cùng lỗi với xác suất `p^2`).
- Xác suất một logical request kiệt cả 3 lần thử (trở thành `GatewayError` và làm case rơi vào fallback) là `p^3`.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi 503 (`p = 0`), nên toàn bộ 352 logical requests đều thành công ngay ở lần thử đầu tiên (`server_calls = requests = 352`), không cần retry và không có case fallback. |
| `fault=0.05` | ~18–19 | 0 | Với `p = 0.05`, kỳ vọng số retry là `352 × (0.05 + 0.05^2) = 352 × 0.0525 ≈ 18.5`. Xác suất một request lỗi cả 3 lần chỉ là `0.05^3 = 0.000125`, nên số request thất bại kỳ vọng trên 352 lời gọi là `0.044 ≪ 1` (xác suất có 0 fallback ≈ 95.7%). |
| `fault=0.2` | ~80–85 | 2–4 (kỳ vọng ~3) | Với `p = 0.2`, xác suất một request lỗi cả 3 lần tăng lên `0.2^3 = 0.008` (0.8%), nên trên ~352 request kỳ vọng có `352 × 0.008 ≈ 2.8` case bị fallback (khi một tool sớm như `get_order` fallback, các tool sau trong case không được gọi nên `requests` thực tế hơi giảm dưới 352). Số retry kỳ vọng ≈ `348 × (0.2 + 0.04) ≈ 83.5`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

<điền: bài nào, thư mục `advanced/...`, cách chạy, ảnh chụp hoặc GIF, test>
