# 線上口語考試

修改這個功能前必讀。只寫現行規則;開發歷程見 `docs/CHANGELOG_RULES.md`。

師大外籍生(NTNU)計畫專用。相關程式:`accounts/models.py`(`OralExamAnnouncement`、`OralExamRegistration`)、`accounts/views.py`、`accounts/forms.py`、`accounts/services.py`;畫面在 `templates/dashboard/admin_v2_panels.html`(Admin)與 `participant_v2_panels.html`(老師)。

## 可見範圍

- 只有 NTNU 老師(`user_program(user).code == "NTNU"`,計畫留空的一般老師視同 NTNU)看得到側邊欄「線上口語考試」。馬里蘭老師與所有學生看不到。
- 側邊欄連結對 NTNU 老師永遠顯示;沒有可看的公告時顯示「目前沒有線上口語考試公告」,已送出的報名摘要仍顯示。
- 老師只看得到已發佈且**報名尚未截止**的公告(`oral_exam_show_announcement`)。
- 已通過者不再看到下一次公告與報名區塊,`submit_oral_exam_registration()` 也會擋。未通過者仍看得到結果與下一次考試。

## 公告(`OralExamAnnouncement`)

- 全站只有一筆「目前這一次」,一律用 `objects.first()`,不保留歷史。
- Admin 填考試日期、報名截止時間、附件年份(最多三個,選填)、附件檔,再「發佈/取消發佈」(`is_published`)。Django Admin 也保留可訂正。
- 所有日期格式與星期都由 `exam_date`、`registration_deadline` 動態算出,不要加重複欄位。
- `full_text`/`attachment_intro_text` 回傳**安全的 HTML**(`format_html`+`mark_safe`,含紅字粗體 `.oral-exam-highlight`)。模板直接 `{{ announcement.full_text }}`,**不可加 `linebreaksbr`**。
- 公告文案(費用、銀行帳戶、姓名、報名方式等)是正式對外文字,照使用者提供的原文,不自行改寫;冒號用全形。
- 附件年份只決定文字,與檔案無關;檔案只有**一份**合併考題。沒填年份時整句附件說明省略。沒附新檔案就保留舊檔。下載:Admin 永遠可以,老師需公告已發佈且是 NTNU。
- `datetime-local` 欄位要設 `input_formats=["%Y-%m-%dT%H:%M"]`。

## 報名(`OralExamRegistration`)

- 欄位:三個可口試時段、繳費紀錄檔。`exam_date` 是**快照值**(不是 FK),`(tutor, exam_date)` 唯一;截止前重送覆蓋同一筆,沒附新檔案保留舊檔。
- 時段用小時(08–16)+分鐘(每 5 分)兩個 `<select>`(`OralExamTimeSlotField`);須在 8–17 時內(最晚 16:30 開始)且三個不重複。顯示為「起–迄(30 分)」(`time_slot_ranges`)。
- **上限 20 人**(`ORAL_EXAM_MAX_REGISTRATIONS`)算的是**已送出**的報名(不分審核狀態),因為送出時已繳費。只擋全新報名,已送出者仍可更新。畫面顯示「目前報名人數(X/20)」,滿額紅色、未滿綠色。
- 審核狀態:`PENDING`、`CONFIRMED`(已登記,**鎖定**不可改)、`NEEDS_REVISION`(補件,不鎖定)、`OTHER`(其他,留言必填,不鎖定)。老師看得到留言。
- 繳費紀錄下載:Admin 與本人。長檔名用 `.payment-proof-filename` 換行。

## Admin 操作(手動安排,不用自動排程)

- 「報名清單」未核對者:「安排 / 補件 / 其他」。「安排」開 `<dialog>`(`data-open-dialog`)填考試時間(必填)、視訊連結(選填,http/https)、留言,同時登記並排入考試名單。
- 可「撤回」:回 `PENDING`,清空留言、審核人、考試時間、公布狀態,並重新編號。任何 Admin 都可撤回。
- 「考試名單」列出該輪全部已登記者,順序依考試時間自動編號(同時間可存檔但提醒)。「編輯」→ 一次整批儲存,任一列無效就整批不存。
- 「公布 / 取消公布」:公布後老師才看得到自己的考試時間與連結(即時讀取最新值);未設時間者略過並提醒。
- 「口語能力審核」欄的「通過 / 未通過」**就是** `QualificationDocument` 的審核(`accounts:review_oral_exam_tutor`)。老師沒上傳過證明時會建立一筆沒有檔案的紀錄;這種紀錄不提供預覽/下載。
- 舊的自動排程(`schedule_oral_exam`、`schedule_oral_exam_registrations()`)與 `save_oral_exam_meet_link` 程式仍在,畫面沒有入口。
- 卡片是 `<details class="panel collapsible-panel">`。
- 側邊欄數字 = 該輪 `PENDING` 報名數。

## 結果公告

- 不另存欄位:`oral_exam_result_for_tutor()` 由 `QualificationDocument` 的通過/未通過與 `reviewed_at`,配上審核日以前最近一場**已登記**的報名推算。沒有已登記報名或審核日早於考試日就不顯示。
- 老師分頁最上方顯示中英文結果公告;通過的公告永久保留。
- 已知限制:登記某場考試後又以證明檔審核通過,會被當成該場結果。

## 自動還原

- 考試日 17:30(含)後,`reset_finished_oral_exam()` 刪除目前公告(`ORAL_EXAM_AUTO_RESET`)。**只由 `process_matching_state` 排程觸發**,不要放進 `synchronize_matching_state()`。
- 報名與考試名單保留,移到 Admin 分頁最下方「過去考試」,每次一張收合卡片;其中仍可標記通過/未通過。

## AuditLog

`ORAL_EXAM_ANNOUNCEMENT_PUBLISHED`/`_UNPUBLISHED`、`ORAL_EXAM_REGISTRATION_SUBMITTED`/`_CONFIRMED`/`_NEEDS_REVISION`/`_OTHER`/`_REVERTED`、`ORAL_EXAM_TIME_SET`、`ORAL_EXAM_SCHEDULE_EDITED`/`_PUBLISHED`/`_UNPUBLISHED`、`ORAL_EXAM_ATTACHMENT_DOWNLOADED`、`ORAL_EXAM_PAYMENT_PROOF_DOWNLOADED`、`ORAL_EXAM_AUTO_RESET`。

## 測試

`accounts/tests.py::OralExamAnnouncementTests`、`OralExamRegistrationTests`。測試日期用相對時間,不要寫死(文字格式測試除外)。
