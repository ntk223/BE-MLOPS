# Chạy và kiểm chứng hệ thống sau cải thiện

Auth bật mặc định. `/health` và `/auth/login` là public; các API nghiệp vụ cần Bearer token. Advisor được xem prediction, review brief và sử dụng phiên chat của mình; admin được thêm quyền đọc audit/chạy evaluation và truy cập các phiên chat. Predictions và briefs là hàng đợi review chung của cố vấn, không phải tài nguyên cá nhân. `AUTH_ENABLED=false` chỉ dùng cho offline demo/test ở môi trường tin cậy.

## Khởi tạo

```bash
pip install -e '.[dev]'
# Đặt DATABASE_URL dùng dialect postgresql+psycopg và JWT_SECRET ngẫu nhiên >=32 ký tự trong .env.
alembic upgrade head
python -m learnguard_backend.api.auth --email advisor@example.edu --name 'Advisor' --role advisor
python -m learnguard_backend.api.auth --email admin@example.edu --name 'Admin' --role admin
uvicorn learnguard_backend.main:app --host 127.0.0.1 --port 8000
```

CLI hỏi mật khẩu bằng getpass (ít nhất 12 ký tự), không đưa mật khẩu vào command line. Tài khoản system của seed không đăng nhập được. Không có endpoint đăng ký công khai. Nếu chưa có JWT_SECRET hợp lệ hoặc database, login trả 503; hệ thống không mở quyền truy cập để chữa lỗi cấu hình. Token hết hạn sau JWT_TTL_MINUTES; mỗi request kiểm tra lại user active/role trong DB. Thay đổi role hoặc vô hiệu user có hiệu lực ở request tiếp theo. Logout frontend xóa session; token đã cấp còn hiệu lực đến expiry trừ khi user bị vô hiệu hoặc secret thay đổi.

Mật khẩu dùng PBKDF2-SHA256 với salt riêng và 600.000 vòng. Cần bảo vệ endpoint bằng HTTPS và giới hạn login tại reverse proxy trước khi mở ra Internet. Cài đặt này dành cho prototype, chưa có SSO hay refresh token.

Frontend: đặt `VITE_USE_MOCK=false`, `VITE_BACKEND_API_URL=http://127.0.0.1:8000`, chạy `npm ci` và `npm run dev`. Để demo mock phải đặt rõ `VITE_USE_MOCK=true`. Real mode không tự chuyển mock khi backend lỗi. HTTP 401 xóa session và đưa người dùng về login; request sinh brief/chat có timeout dài hơn request đọc dữ liệu. Không tự retry thao tác sinh nội dung để tránh tạo trùng hoặc tính phí trùng.

## Thay đổi contract

- POST `/auth/login`: `{email,password}` → `{access_token,token_type,expires_in,role,display_name}`.
- POST `/briefs/{id}/decision`: `{decision:"accepted"|"rejected",feedback?:string}`. Feedback tối đa 4.000 ký tự, được lưu cùng user_id và trả lại trong response.
- Citation mới dùng `feature_name` canonical, `raw_feature_name` cùng ID, `display_name` dành cho UI. Evaluator chấp nhận raw_feature_name trong dữ liệu cũ và các input features thực sự cung cấp cho LLM.
- Brief content lưu hash prompt và guidelines. Cả direct brief và chatbot đều dùng advisor_guidelines.md; nhóm cần xác nhận nội dung file này với giảng viên.
- Thống kê above_threshold dùng threshold trong từng prediction, không còn ngưỡng dashboard cố định 0,6.
- Evaluation toàn skipped hiển thị skipped; ML CLI trả exit 2 khi một subject không có check thực thi. Exit 1 vẫn là fail và exit 0 là không fail/incomplete. WARN vẫn không tự chặn; quy trình promotion cần kiểm tra required checks.
- EVALUATIONS_DIR nên là đường dẫn tuyệt đối; runner truyền đúng đường dẫn qua --evaluations-dir, và DSN qua environment thay vì argv.

Chat ghi call telemetry cho reply và finalize; finalize lỗi có trạng thái fallback_review. Các tin gần đây được lấy theo created_at/message_id giảm dần rồi đảo về thứ tự thời gian, sau đó áp dụng cửa sổ và token budget. Lịch sử tổng hợp được giới hạn 50 tin gần đây, không phải toàn bộ phiên dài vô hạn.

## Kiểm tra

Unit/regression: `python -m unittest discover -s tests -v`. Test auth kiểm tra token hết hạn, audience, user inactive, RBAC và quyền phiên chat. Integration cần PostgreSQL test riêng tại localhost:5432 với user/database learnguard; nạp db_seed_full.sql và chạy migration. Test seed kỳ vọng 15.724 predictions như file SQL hiện có. Test raw activity được bỏ qua khi không có OULAD local. Tuyệt đối không nạp SQL seed vào database đang vận hành vì file seed có DROP TABLE.

CI dựng PostgreSQL riêng và chạy test với provider giả. CI chưa được chạy trên GitHub cho tới khi thay đổi được push. Không coi test fake-provider là bằng chứng về chất lượng câu trả lời của provider thật.
