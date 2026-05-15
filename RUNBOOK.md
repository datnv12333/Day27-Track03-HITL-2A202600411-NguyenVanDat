# RUNBOOK — Hướng Dẫn Chạy Toàn Bộ Hệ Thống HITL PR Review Agent

> Tài liệu này hướng dẫn chi tiết cách chạy toàn bộ hệ thống từ đầu đến cuối, bao gồm 4 core exercises và 4 bonus challenges.

---

## 📋 prerequisites

- Python 3.11+
- uv package manager
- GitHub Personal Access Token (PAT) với scope `public_repo`
- OpenRouter API key (hoặc OpenAI API key)

---

## 🔧 Bước 1: Cấu Hình Environment

### 1.1 Cài đặt dependencies

```bash
uv sync
```

### 1.2 Cấu hình environment variables

```bash
# Copy file template
cp .env.example .env

# Chỉnh sửa .env
```

Thêm các biến sau:

```env
# LLM Configuration
OPENAI_API_KEY=sk-proj-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# GitHub Configuration
GITHUB_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# Optional: Override model
LLM_MODEL=gpt-4o-mini
```

### 1.3 Tạo GitHub PAT (nếu chưa có)

1. Truy cập: <https://github.com/settings/tokens/new>
2. Note: `HITL-PR-Review-Agent`
3. Expiration: 30 days
4. Scopes: tick **`public_repo`**
5. Generate token → copy ngay (chỉ hiện 1 lần)

---

## 🚀 Bước 2: Chạy Từng Exercise

### Exercise 1 — Confidence Routing

Kiểm tra routing dựa trên confidence score:

```bash
# High confidence → auto_approve
uv run python exercises/exercise_1_confidence.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/1

# Low confidence → escalate
uv run python exercises/exercise_1_confidence.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/2
```

**Expected output**: Hai PRs chạy ra **khác nhau** branches.

---

### Exercise 2 — HITL với Interrupt()

Kiểm tra human-in-the-loop pause/resume:

```bash
uv run python exercises/exercise_2_hitl.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/1
```

**Expected output**:

- Terminal pause
- Hiển thị green panel với review summary
- Hỏi: `approve/reject/edit?`
- Sau khi input → resume và post comment

---

### Exercise 3 — Escalation với Q&A

Kiểm tra escalation flow khi confidence thấp:

```bash
uv run python exercises/exercise_3_escalation.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/2
```

**Expected output**:

- Terminal hiển thị yellow panel
- Hiển thị risk factors
- Hỏi từng câu hỏi cụ thể
- Sau khi trả lời xong → LLM synthesize refined review
- Refined confidence cao hơn ban đầu

---

### Exercise 4 — SQLite Audit Trail

Kiểm tra audit log và replay:

```bash
# Chạy review với audit trail
uv run python exercises/exercise_4_audit.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/1

# Note thread_id từ output

# Replay session
uv run python -m audit.replay --thread <thread_id>

# List recent threads
uv run python -m audit.replay --list

# SQL inspection
sqlite3 hitl_audit.db "SELECT action, confidence, decision FROM audit_events ORDER BY id;"
```

**Expected output**:

- Every node emits audit entry
- Replay hiển thị full session timeline
- SQLite có 10+ rows cho 1 session

---

### Exercise 5 — Streamlit Approval UI (Web Interface)

Chạy web UI cho approval workflow:

```bash
uv run streamlit run app.py
```

**Expected output**:

- Browser mở tại `http://localhost:8501`
- Form nhập PR URL
- Approval card với 3 buttons (Approve/Reject/Edit)
- Escalation card với question form
- Sidebar hiển thị recent sessions

---

## 🎁 Bước 3: Chạy Bonus Challenges

### Bonus 1 — Time-Travel Debugging

List checkpoints và resume từ checkpoint cũ:

```bash
# List tất cả checkpoints cho 1 thread
uv run python -m audit.time_travel --thread <thread_id> --list

# Interactive mode: chọn checkpoint, thử alternative answer
uv run python -m audit.time_travel --thread <thread_id> --interactive

# Resume từ checkpoint cụ thể
uv run python -m audit.time_travel --thread <thread_id> --checkpoint <checkpoint_id>
```

**Expected output**:

- Bảng liệt kê tất cả checkpoints
- State snapshot tại mỗi checkpoint
- Có thể resume với different human responses

---

### Bonus 2 — Confidence Calibration Analysis

Phân tích độ chính xác của confidence score:

```bash
uv run python -m audit.calibration
```

**Expected output**:

- Overall calibration stats
- Calibration by confidence bucket table
- Risk level vs decision correlation
- Recommendations (over/under-confident)

---

### Bonus 3 — Multi-Reviewer Fan-Out

Escalate cùng PR đến nhiều reviewers:

```bash
uv run python exercises/exercise_5_multi_reviewer.py \
  --pr https://github.com/VinUni-AI20k/PR-Demo/pull/1 \
  --reviewers alice,bob,charlie
```

**Expected output**:

- Fan-out đến 3 reviewers
- Aggregate responses
- Tính avg confidence và disagreement
- Consensus-based recommendation

**Lưu ý**: Demo ở đây chỉ chạy single-threaded. Real implementation sẽ dùng `Send` API để parallel execution.

---

### Bonus 4 — Auto-Edit Feature

LLLM rewrite review khi human chọn "edit":

```bash
# Chạy exercise 4
uv run python exercises/exercise_4_audit.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/1

# Khi prompt "approve/reject/edit?", chọn: edit
# Nhập feedback chi tiết
# LLM sẽ rewrite review incorporating feedback
```

**Expected output**:

- LLM re-prompts với human feedback
- Rewrite review with improved clarity
- Refined confidence thường cao hơn

---

## 🧪 Bước 4: Full Integration Test

Chạy toàn bộ flow end-to-end:

```bash
# 1. Tạo thread mới
THREAD_ID=$(uuidgen)
echo "Thread ID: $THREAD_ID"

# 2. Chạy Exercise 4 với PR #1 (human_approval path)
uv run python exercises/exercise_4_audit.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/1

# 3. Replay
uv run python -m audit.replay --thread $THREAD_ID

# 4. Calibration analysis
uv run python -m audit.calibration

# 5. Time-travel
uv run python -m audit.time_travel --thread $THREAD_ID --list
```

---

## 📊 Bước 5: Verification Checklist

### Core Functionality

| Test | Command | Expected Result |
|------|---------|-----------------|
| Exercise 1 | `exercise_1_confidence.py --pr #1` | `auto_approve` or `human_approval` |
| Exercise 1 | `exercise_1_confidence.py --pr #2` | `escalate` |
| Exercise 2 | `exercise_2_hitl.py --pr #1` | Pause → approve → comment posted |
| Exercise 3 | `exercise_3_escalation.py --pr #2` | Questions → answers → refined conf ↑ |
| Exercise 4 | `exercise_4_audit.py --pr #1` | 10+ audit rows |
| Exercise 4 | `audit.replay --thread <id>` | Full session timeline |
| Exercise 5 | `streamlit run app.py` | Web UI works |

### Bonus Features

| Test | Command | Expected Result |
|------|---------|-----------------|
| Bonus 1 | `time_travel --list` | Checkpoints listed |
| Bonus 2 | `calibration` | Analysis table |
| Bonus 3 | `multi_reviewer --reviewers alice,bob` | Aggregate result |
| Bonus 4 | `exercise_4_audit.py` + edit | LLM rewrite |

---

## 🐛 Troubleshooting

### 403 Forbidden khi post comment

**Lỗi**: GitHub token thiếu scope

**Fix**:

```bash
# Kiểm tra token scope
curl -H "Authorization: Bearer $GITHUB_TOKEN" \
     https://api.github.com/user/repos

# Tạo PAT mới với public_repo scope
# https://github.com/settings/tokens/new
```

### 404 Not Found khi fetch PR

**Lỗi**: Repo URL sai hoặc không có quyền

**Fix**:

```bash
# Test repo access
curl -I https://api.github.com/repos/VinUni-AI20k/PR-Demo

# Nếu fork repo, dùng URL của bạn
--pr https://github.com/YOUR_USERNAME/PR-Demo/pull/1
```

### LLM overconfident (không escalate)

**Lỗi**: Confidence threshold quá thấp

**Fix**:

```python
# Tạm thời raise threshold trong common/schemas.py
AUTO_APPROVE_THRESHOLD = 0.85  # Thay vì 0.73
ESCALATE_THRESHOLD = 0.70      # Thay vì 0.58
```

### Time-travel: checkpoint_id not found

**Lỗi**: Thread ID không khớp

**Fix**:

```bash
# List tất cả threads
uv run python -m audit.replay --list

# Dùng đúng thread_id từ list
uv run python -m audit.time_travel --thread <correct_thread_id> --list
```

### Streamlit: interrupt không pause

**Lỗi**: Checkpointer chưa được configure

**Fix**:

```python
# Trong app.py, đảm bảo:
async with AsyncSqliteSaver.from_conn_string(db_path()) as checkpointer:
    await checkpointer.setup()
    app = build_graph(checkpointer)  # NOT None
```

---

## 📁 File Structure

```
VinUni-AI20k-Day27-Track03-HITL-main/
├── README.md                  # Main documentation
├── KẾ-HOẠCH-HOÀN-THIÊN.md    # Implementation plan
├── RUNBOOK.md                 # This file
├── pyproject.toml
├── .env.example
├── .env                       # Your secrets (gitignored)
│
├── common/                    # Shared utilities
│   ├── __init__.py
│   ├── llm.py                 # LLM factory
│   ├── github.py              # GitHub API client
│   ├── db.py                  # SQLite helpers
│   └── schemas.py             # Types (ReviewState, PRAnalysis, AuditEntry)
│
├── exercises/                 # YOUR IMPLEMENTATION
│   ├── exercise_1_confidence.py    # Confidence routing
│   ├── exercise_2_hitl.py          # HITL with interrupt
│   ├── exercise_3_escalation.py    # Escalation Q&A
│   ├── exercise_4_audit.py         # Audit trail + auto-edit
│   └── exercise_5_multi_reviewer.py # Bonus: Multi-reviewer
│
├── audit/                     # Audit infrastructure
│   ├── __init__.py
│   ├── schema.sql             # audit_events table
│   ├── replay.py              # Session replay
│   ├── calibration.py         # Bonus: Calibration analysis
│   └── time_travel.py         # Bonus: Time-travel debugging
│
└── app.py                     # Exercise 5: Streamlit UI
```

---

## 🎯 Demo Script (5 phút)

### Phần 1: Core Features (3 phút)

```bash
# 1. Demo confidence routing (30s)
uv run python exercises/exercise_1_confidence.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/1

# 2. Demo HITL interrupt (1 phút)
uv run python exercises/exercise_2_hitl.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/1

# 3. Demo escalation (1 phút)
uv run python exercises/exercise_3_escalation.py --pr https://github.com/VinUni-AI20k/PR-Demo/pull/2

# 4. Demo audit trail (30s)
uv run python -m audit.replay --list
```

### Phần 2: Bonus Features (2 phút)

```bash
# 5. Demo calibration (30s)
uv run python -m audit.calibration

# 6. Demo time-travel (30s)
uv run python -m audit.time_travel --thread <latest_thread_id> --list

# 7. Demo Streamlit UI (1 phút)
uv run streamlit run app.py
```

---

## 📝 Ghi Chú

- **Thread IDs** được generate ngẫu nhiên cho mỗi session
- **Audit DB** nằm trong `hitl_audit.db` (SQLite file)
- **Checkpoints** cũng lưu trong cùng file DB (schema khác)
- **Reset completely**: `rm hitl_audit.db`

---

## 📞 Support

- **Document**: [README.md](README.md)
- **Issues**: Check README FAQ section

---

**Happy coding!** 🚀
