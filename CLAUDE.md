# CLAUDE.md

本文件供 Claude Code 與其他 AI coding agent 在專案啟動時快速取得正確脈絡。除非使用者明確改變需求,請以**目前程式碼、資料庫約束與測試**為準,不要只依 README 或歷史對話推測功能。

> 最後重整:2026-12-31
> 專案路徑:`/Users/Qiangqiang/Desktop/CSL`
> Git remote:`https://github.com/Karma-1827/CSL.git`(**public**,不可提交個資或密鑰)
> **正式站已上線使用中**(真實名冊與配對),不是空白測試站。
>
> 本檔只寫**現行的業務規則與慣例**。其他文件:
> - `docs/rules/ORAL_EXAM.md` — 線上口語考試規則(改該功能前必讀)
> - `docs/CHANGELOG_RULES.md` — 2026-12-15 重整前的完整原文:各規則的日期、原因、踩過的坑。查「為什麼這樣設計」時再搜尋,不必整份讀
> - `docs/PROGRESS.md` — 開發進度、已知缺口、未定案決策
> - `docs/DEPLOY.md` — 部署步驟、本機啟動與部署前驗證指令
> - `docs/SECURITY_CHECKLIST.md` — 師大資訊中心防護基準逐條盤點(只有資安任務需要)

## 1. 專案目的與背景

國立臺灣師範大學華語文教學系「華語實習暨輔導系統 / Mandarin Practicum and Tutoring System」(`MPTS`,舊名「華語輔導系統」)。

- 華語系研究所學生以輔導外籍生累積畢業實習時數;大學部因修課使用;博士生累積輔導經驗。
- 師大外籍生需要華語輔導;馬里蘭大學等合作計畫學生需要語言交換及時數證明。
- 取代紙本流程:約 300–600 人在同一平台完成名冊核對註冊、匿名配對、排課、簽到、雙方課堂紀錄與互認、審核、私訊、時數統計、證明下載,以及 Admin 總覽與匯出。

## 2. 角色與功能

角色定義於 `accounts.models.Role`。UI 一律稱「老師 / Teacher」與「學生 / Student」;`Tutor`、`Tutee` 只是程式內名稱。

### Admin(管理員)

- 由 `createsuperuser` 或 Django Admin(`/system-admin/`)建立,不能公開註冊。多位管理員各有帳號;一般管理員可能 `is_staff=False`。
- 審核類操作(口語能力、解除配對、課程、補登、口試)任何 Admin 都可執行與撤回,不做逐筆歸屬限制。
- 可在 `/profile/` 改中文姓名(必填)、英文姓名、Email、密碼(留空不改;改密碼呼叫 `update_session_auth_hash()`)。姓名用於各處審核人顯示(`User.bilingual_name`)。
- 個人資料表單驗證失敗時直接 render 帶錯誤的表單,成功才 redirect(老師/學生亦同,`_profile_context()`)。
- Django Admin 連結:帳號選單的入口僅 `is_superuser` 顯示。已知落差:dashboard 另有幾個 Django Admin 連結(待回覆邀請「管理全部」、合作計畫空狀態)未限制身分,沒有 `is_staff` 的人點了會卡在登入頁。

**Dashboard 側邊欄順序**:系統總覽、公告欄管理、學生名冊、口語能力審核、課程總覽、出缺席、課程審核、課堂通報、異常回報、配對管理、解除配對、配對排除、線上口語考試、學期設定、上課文件、名冊匯入、姓名更正、資料匯出、系統紀錄。Admin 不顯示「匿名媒合」提示(只給老師/學生)。

- **系統總覽**:名冊/註冊/角色/配對/邀請統計;在線人數(未過期且已登入的 session 數)與累計登入次數(`LOGIN_SUCCESS` 筆數)。「目前學期」小方塊取所有計畫中最早開始的啟用學期。
- **姓名更正**(老師端側欄在「異常回報」前、Admin 端在「名冊匯入」後):Admin 設定開放起訖時間(`NameCorrectionSetting`,單筆;未設定或不在區間內即未開放)並列出使用者送出的申請(以使用者為單位,每人一列、展開看全部筆數,最新一筆有效;目前只有老師能提交)(`NameCorrectionRequest`:送出當下的原姓名快照由伺服器從帳號抓、更正後姓名、聯絡 Email、紙本檢附證件)。只有老師能提交(至少一項更正、至少一種證件、更正後不得與目前相同;每人最多 `NAME_CORRECTION_MAX_SUBMISSIONS`=3 次,用完即擋;每筆可下載帶資料的 PDF 表單 `accounts:name_correction_pdf`);紙本仍須簽名送系辦才算完成,系統只留紀錄,**不會自動改姓名**,由 Admin 到 Django Admin 修改。
- **學生名冊** `#roster`:唯讀瀏覽,可依學號/姓名、身分、計畫、註冊狀態篩選,每頁 30。新增修改刪除只在 Django Admin。
- **名冊匯入**:每個啟用中的 `PartnerProgram` 一張卡片,含「Tutor 名單」與「學生名單」兩個上傳區。`category_code`:學生用計畫代碼;老師在 `NTNU` 用 `TUTOR`,其他用 `TUTOR:<代碼>`。快速匯入讀前兩欄「學號＋身分別」(本地生/僑生/港澳生/陸生/外籍生及中英別名;單欄舊清單也接受),只新增學號或補既有空白身分別,不覆蓋非空值,不合法列略過並提示。「進階匯入」(完整欄位)只新增、逐列驗證 all-or-nothing。實作在 `accounts/services.py`。
- **口語能力審核**:待審核與最近 30 筆審核紀錄(含上傳說明、備註、審核人、檔案連結、「撤回」回 `PENDING`)。`QualificationDocument` 每位老師一筆,重傳覆蓋。系辦名單(「學號＋語音=**通過**」的 Excel,`DepartmentOralExamPass`,累加式)只作**提示徽章**,絕不自動核准;`list_type` 區分「語音通過」(NTNU)與「馬里蘭修課名單」,上傳時選擇。
- **出缺席**:「老師」「學生」兩卡各含簽到/課堂紀錄小分頁(準時/遲交依 `is_makeup`;不含已取消課程;只列已有紀錄者;每頁 5,各自搜尋排序)。第三卡「學生總覽」:配對過的學生的累計準時/遲交/缺席(缺席=課堂已結束且沒有簽到或紀錄;`tutee_attendance_summary()`;排除 `TEST-`;每頁 10,預設依遲交遞減)。
- **學生標籤** `TuteeTag`(每人最多 8 個、各 20 字):只出現在 Admin 學生總覽與老師「尋找學生」候選卡。**學生本人與配對後都看不到**,不可放進共用的 `anonymous_tutee_profile()`;畫面提醒勿寫姓名學號。
- **課程總覽**:全系課程、老師名單、個人課表、未完成課程;可依合作計畫篩選(看**學生**的計畫,同一老師可跨計畫);學期下拉依名稱合併跨計畫同名學期。
- **配對管理**:配對列表搜尋+狀態篩選+分頁(每頁 20)、待回覆邀請、手動配對。
- **行政檔案** `accounts:admin_user_profile`:單一老師/學生的唯讀彙整(基本資料、Profile、口語能力、配對、各學期課程時數、通報回報各 20 筆、全部課程分頁 5 筆)。刻意不放操作按鈕。dashboard 各清單的老師/學生**姓名**連到此頁(學號不加連結;審核人是 Admin,不連)。
- 其他:學期設定/封存、解除配對審核、課程審核、通報與回報、資料匯出、`HourAdjustment` 行政更正、公告、上課文件。改使用者密碼透過 Django Admin。

### Tutor(老師;華語系學生)

- 一個學號只能有一種角色。學制於註冊第二階段自選;身分類別由名冊預填,註冊第一階段核對,之後唯讀,更正聯絡系辦。
- Profile:中英文姓名、性別、母語、國籍、系所、聽說讀寫 1–5、簡介、時段、安全問題。
- 口語能力證明(PDF/JPG/PNG,≤1 MB,可附 300 字 `tutor_note`);**`APPROVED` 才能配對**。重新送審必須真的帶新檔案(`"file" in request.FILES`),否則拒絕且不動任何欄位。
- 匿名瀏覽學生並邀請;同學期最多 2 位學生;可接受/拒絕/取消邀請;配對後看完整資料與私訊;可申請解除。
- 只有老師能排課、改課、取消、建立每週課程,以及取消自己或學生的簽到。
- 每堂課簽到、寫紀錄、確認對方。可看時數與下載 PDF 證明。

### Tutee(學生)

- 名冊核對後註冊,填姓名、華語程度、學習時間、聽說讀寫、加強項目、需求、時段。身分別與計畫由名冊指定。
- 接收邀請、看匿名老師資料;配對後看完整資料與私訊。課程由老師安排(線下協調,系統不需接受)。
- 與老師相同的簽到/紀錄/互認;可申請解除;同學期不能與原老師再配。

### 合作計畫(`PartnerProgram`)

`RosterEntry.program` FK(Tutee 必填;Tutor 留空**代表 NTNU**)。新增計畫在 Django Admin 即可,不改程式。欄位:`allow_tutee_initiate_invitation`、`tutee_can_download_hours`、`class_documents_enabled`,以及 Tutor/Tutee 版證明的檔名、中英標題、計畫名稱、活動文字(中英都要填)。

| 代碼 | 學生可主動邀請 | 學生可下載時數 | 備註 |
|---|---|---|---|
| `NTNU` | 否 | 是 | 受輔導證明 / 實習證明 |
| `MARYLAND` | 是 | 是 | 語言交換(服務)證明;老師限大學部;開放上課文件 |
| `OTHER` | 否 | 是 | `is_active=False`,尚無實際合作 |

- 證明底圖共用 `tutoring/resources/certificate_templates/csl_template_v2.pdf` 與 `csl_logo.png`,文字、簽名、系戳由 `tutoring/certificate_pdf.py` 疊上;計畫的證明「檔名」欄位已不決定底圖,只檢查非空。
- `is_active=False` 只隱藏匯入卡片與快速匯入網址(404),不影響既有學生功能。
- 時數上限沒有 per-program 例外;新增計畫前向系辦確認邀請權限與用詞。

### 線上口語考試

NTNU 老師專用:公告、報名(三個時段+繳費紀錄,上限 20 人)、Admin 手動安排時間與公布、通過/未通過等同口語能力審核、考試日 17:30 自動還原。**細節見 `docs/rules/ORAL_EXAM.md`,修改前必讀。**

## 3. 系統邊界(目前不做)

- 不串 Google/OAuth/SSO/校務系統;不寄 Email、簡訊、推播、行事曆。
- 不用 GPS/QR 驗證簽到;不處理金流;不提供視訊教室、教材作業系統、影音儲存。
- 私訊不是 WebSocket 即時聊天;沒有 native app。
- 使用者不能選或改角色;同一學號不能兩種角色;Admin 不開放註冊。
- 不自動配對或推薦排序,只依資格排除,篩選只是縮小清單。
- 不強迫每週有課、不要求滿 100 小時、不限 09:00–19:00、不用假課程補時數、證明不需 Admin 核發。

舊版專案 `/Users/Qiangqiang/Desktop/CSL-system`(React+Express)只能參考概念與 UI,**不可直接複製其 API、SQL 或 JSX**。

## 4. 核心業務邏輯

### 4.1 名冊、註冊與帳號恢復

- 學號 = `User.username` = `RosterEntry.student_id`,唯一;名冊正規化大寫,查找不分大小寫。
- 註冊只接受 `is_enabled`、未 claimed、角色為老師/學生的名冊。第一階段以「學號＋身分別」核對,建立 `RegistrationDraft`(只存密碼雜湊,30 分鐘)。
- `/register/confirm/` 確認學號後才能進第二階段(session 旗標 `registration_confirmed`);GET `/register/` 清除草稿與旗標。第二階段成功才建立 `User` 並設 `claimed_at`,姓名寫回名冊。
- Email 必填(只驗格式,拒絕控制字元 `validate_email_no_control_characters`);沒有暱稱欄位。
- 安全問題三題不可重複(表單+DB constraint);新註冊用 `ACTIVE_QUESTION_CHOICES`,回復用完整 `QUESTION_CHOICES`。
- 密碼 ≥10,Django validators + `BilingualPasswordComplexityValidator`(大小寫、數字、符號)。
- 忘記密碼:學號+三題答案(只存 hash);同 IP+學號 15 分鐘 5 次;通過後 10 分鐘內設新密碼。
- `account_status=SUSPENDED` 禁止登入。
- `/profile/` 可改電話、Email、性別、母語、國籍、系所、程度、簡介、時段等,立即生效(`PROFILE_UPDATED`);姓名、學號、安全問題不可改。配對沒有資料快照,對方看到即時資料。
- `/preview/*` 只在 `DEBUG=True`。

### 4.2 學期

- 只有起訖日,沒有獨立配對期間。選填的 `makeup_extended_until`(晚於 `ends_on`)只延長簽到與課堂紀錄的補登期限,不影響排課、學期狀態與證明開放時間。`Semester.program` 可空:`None`=舊版共用期間(保留相容)。新增必選計畫,編輯可留空。重疊只在同一 `program` 值內禁止。
- `active_semester(program, early_days=0)`:先找該計畫專屬,找不到退回共用。`user_program(user)`:計畫留空的老師回傳 **NTNU 物件**,不是 `None`。
- **配對(瀏覽、邀請、接受)提前 7 天開放**(`MATCHING_EARLY_OPEN_DAYS`);排課只能落在 `pairing.semester` 起訖內。
- 老師/學生 dashboard 的「目前配對」只看 `status=ACTIVE`,**不限學期日期**。
- 結束超過 6 個月 → `is_active=False`(不刪資料)。結束後 active pairing 自動結束、pending release 自動處理。
- 正式環境須排程 `python manage.py process_matching_state`。
- 改日期是回溯性的(補登期限、下載開放時間即時計算)。刪除只限沒有任何 `Pairing`;有配對且已結束只能封存;未結束只能編輯。
- 日期 widget 要 `format="%Y-%m-%d"`。
- 下拉選單跨計畫同名學期要標計畫名(`SemesterChoiceField`)。

### 4.3 匿名資料與邀請

**配對前不得顯示姓名、英文名、學號、電話、Email。** 匿名欄位:

- 學生:性別、母語、國籍、華語程度、加強項目、學習時間、需求、時段(老師端另有 Admin 標籤)。
- 老師:性別、母語、國籍、四項教學能力、簡介、時段。

配對後顯示姓名與 Email(`accounts:matched_profile` 僅 `ACTIVE`,否則 404;私訊頁含已結束配對)。**配對雙方永遠看不到彼此學號**(Admin 畫面照常顯示)。

篩選(`anonymous_*_candidates(filters=)`):性別/程度/母語精準比對,加強項目 AND,星期/時段各自 OR 後取交集;老師端候選沒有程度與加強項目。GET 參數一律白名單或清理(NUL byte 曾造成 500)。

**測試帳號**(學號 `TEST-` 開頭):不出現在真實使用者候選清單,`send_invitation()` 也擋;測試帳號彼此用 `create_admin_pairing()` 配對。卡片上的 TEST 標籤是伺服器算的布林值,不傳學號。

**計畫範圍** `tutor_can_serve_program()`:老師沒有計畫只能配 NTNU 學生;列入某計畫名單只能配該計畫;馬里蘭另限大學部。候選清單與 `send_invitation()` 都要檢查。

邀請規則:

- 有效 5 天(`EXPIRED`);老師須 `APPROVED` 且有名額。學生能否主動邀請看計畫設定。接受即建立 Pairing,不需 Admin。
- 學生同學期最多 1 位老師,老師最多 2 位學生。
- **學生只要有一筆 PENDING 邀請即鎖定**(不分發起方),其他老師不能邀、候選清單隱藏(發邀者本人仍看得到)。老師端不套用此鎖。
- 每人 PENDING 上限 3(雙向合計)。接受後,該學生及名額已滿老師的其他 pending 自動取消。
- `(semester, tutor, tutee)` 永久唯一:同學期配過就不能再配。
- 所有邀請狀態變化寫 `AuditLog`(系統事件 `actor=None`);Dashboard「歷史紀錄」列最近 20 筆,仍匿名。
- 配對排除(`create_matching_exclusion`)的組合不可配對。

**Admin 手動配對** `create_admin_pairing()`:免邀請,其他資格檢查相同;非 NTNU 計畫的老師可多 1 位(上限 3),NTNU 仍 2;所選學期若有 `program` 必須等於學生計畫。記 `created_by` 與 `ADMIN_PAIRING_CREATED`。時數上限不放寬。

### 4.4 解除配對

- 雙方都可申請,同一配對同時一筆 pending。
- `NO_SHOW`、`UNREACHABLE`、`SCHEDULE_CONFLICT`:48 小時未處理自動解除。`CONDUCT`、`OTHER`:必填說明,只能人工決定。
- 核准/自動解除:Pairing `ENDED`,未來課程取消,已完成時數保留。拒絕:維持 active。
- **對方看到的理由**:`CONDUCT`/`OTHER` 顯示「其他原因」且隱藏 `reason_note`(`is_sensitive_reason`/`counterpart_reason_display`,不在 template 重複判斷)。
- **管理員 `review_note` 雙方都原文可見**。老師/學生頁面**不顯示審核人是誰**,只顯示時間。
- 通知:待審時在配對卡下方;有結果時只給「對方」一個橫幅,按「我知道了」才消失。「解除配對結果」頁列出本人涉及的全部紀錄。
- 撤回(`revert_pairing_release_decision`)只限人工 `APPROVED`/`REJECTED`,不含 `AUTO_APPROVED`。撤回核准會恢復 `ACTIVE`,並還原**因該次核准**取消的課程;自動解除計時重新起算 48 小時。

### 4.5 排課與額度

- 只有 active 配對的老師可排。時長 0.5/1/1.5/2;開始時間任意但分鐘為 5 的倍數。正式時數依排課時數。
- 新課須在未來且在學期內(錯誤訊息與排課面板顯示起訖日)。可每週重複,截到學期末。
- 週=週一至週日。上限:每配對每週 2 小時、每配對每學期 32、老師每學期 64。所有未取消課程都計,取消才釋放。
- 馬里蘭排課面板只顯示**建議文字**(每週一次 30 分中文,可另外自由練英文),不是規則。
- 已有簽到或紀錄的課不能自行改/取消;過去課程結束後 21 天內可取消或改到未來。重複課程可改單堂或本堂及後續(後續有活動紀錄只能改單堂)。

### 4.6 簽到、課堂紀錄、互認與有效時數

流程(所有角色與計畫相同):雙方各自簽到 → 各自寫紀錄 → 互相確認(確認無誤/請對方修改/回報問題)→ **每一堂課都要 Admin 核准**才算有效時數。

`class_is_valid()`:未取消、2 簽到、2 紀錄、2 筆完整 `CONFIRMED`、`ClassReview.status == APPROVED`。「已排時數 Reserved」與「有效時數 Verified」不可混用。

**簽到**

- 上課前 10 分鐘開放;下課 30 分鐘後算補簽,必填原因。
- 老師可取消自己或該學生的簽到(`cancel_check_in`);課程已取消、沒簽到、對象已寫紀錄、審核已 `APPROVED` 時擋下。學生不能取消。

**課堂紀錄**

- **下課後才開放**(畫面也不顯示表單,伺服器端把關);下課 24 小時後算補登,必填原因。
- 欄位:`location`、`topic`(本次教學目標)、`content`(教學範圍與流程,500)、`materials_used`(200)、`individual_progress`(500)、`remarks`(心得/改善,選填,500)、`evidence_links`。舊紀錄的空值顯示「未提供(此紀錄建立於欄位新增前)」。`reflection` 欄位已棄用。
- 佐證連結:只收 `https://`,最多 5;**老師至少 1,學生 0–5 選填**(授課照片由老師拍)。`attachment` 只是歷史相容,不再上傳但舊檔要能下載,不可移除欄位。
- 有字數上限的 `<textarea>` 一律用 `NewlineNormalizingTextarea`(`\r\n`→`\n`,否則伺服器字數多於畫面)。

**補簽/補登**:期限為學期結束後第 1 天 23:59:59(有 `makeup_extended_until` 則到該日 23:59:59)。**老師**每學期補簽到、補紀錄各 5 次(該學期設有 `makeup_extended_until` 時不限);學生沒有次數上限。

**修改紀錄與鎖定**

- **只有第一次送出需要雙方確認**;之後任何修改不刪對方確認、不退回 `WAITING`。若原狀態為 `REJECTED`/`REVISE`,直接回 `PENDING`。
- `APPROVED` 後鎖定:紀錄不可改、確認按鈕隱藏且伺服器拒絕(只留確認結果)。撤回核准即解鎖。
- 每次儲存(含首次)寫 `ClassRecordRevision`;Admin 詳情頁「老師/學生編輯紀錄」只顯示有差異的欄位(前/後)。

**審核狀態 `ClassReviewStatus`**

| 狀態 | 說明 |
|---|---|
| `WAITING` | 雙方尚未互相確認 |
| `PENDING` | 等待管理員核准 |
| `APPROVED` 通過 | 計入有效時數,鎖定紀錄 |
| `REVISE` 待補正 | 可修改後重審(詳情頁顯示「已補正+時間」) |
| `REJECTED` 未通過 | 不計入,仍可修改重送 |
| `CONTACT` 聯繫管理員 | 鎖住老師(學生仍可編輯) |

- 決定只從 `PENDING` 受理(`review_class_session`),每次寫一筆 `ClassReviewDecision`。
- **撤回=刪除那一筆決定**(`delete_class_review_decision`),每張歷史卡片都有按鈕;刪的是最新一筆才退回 `PENDING`。
- 「上一則留言」讀 `decisions` 最新一筆,不是 `review_note`。
- 老師/學生看得到狀態、審核意見、時間,**看不到審核人姓名**。
- 審核意見是白名單清理過的 HTML(`tutoring/richtext.py`),顯示一律用 `rich_note` filter;編輯器 `rich-note-editor.js`,下方有「常用意見」按鈕(`data-preset-text`)。
- **待討論**:不是狀態,是 `PENDING` 上的旗標(`discussion_flagged_at`),只有 Admin 看得到;做出任何決定即清除。移入後對方又更新紀錄顯示紅點。
- **聯繫管理員**:累計 `REVISE` ≥5 且從未鎖過才出現「請聯繫系辦」,意見固定文字。解鎖(`unlock_class_review`)回 `REVISE` 並寫一筆固定意見的決定,之後不再提供此選項;在下次決定前仍留在該區塊。
- Dashboard「課程審核」依**學生**的合作計畫分成「師大外籍生」(非馬里蘭者)與「馬里蘭」兩個小分頁,各自一組以下區塊,分頁參數帶前綴(`ntnu_`/`maryland_`):等待管理員核准、等待雙方確認、通過、未通過、待補正、待討論(紫)、聯繫管理員(橘);各自分頁(每頁 7)。清單**只供導覽**,決定一律在詳情頁。待補正累計 ≥5 的卡片淡灰。
- 詳情頁:決定表單在最下方,只在 `PENDING` 顯示,右上標**學生**的計畫;Admin 頁的「確認結果」要用 `subject_id`(被確認者)篩選。

### 4.7 課堂通報與異常回報

兩套獨立機制,不要合併。

**課堂通報 `ClassAlert`**(上課中緊急):只在課程開始到結束間開放;原因四類,OTHER 必填;每人每堂一筆 active。通報者可取消(`CANCELLED`);Admin「紀錄」(`RESOLVED`)並留備註,可撤回(若已另有 active 通報會擋)。已紀錄的備註通報者看得到。

**異常回報 `IncidentReport`**(任何時間、**不綁課程**):分類含學生/老師缺席、場地、學習進度、人身安全、系統問題、其他;可附一個私有附件(PDF/JPG/PNG,約 1 MB);不能撤回,可多筆。通報者可在自己的回報下追加回覆(`IncidentReportReply`,單向);追加會讓已紀錄的回到未紀錄,但保留原備註。Admin 清單顯示學號,歷史可展開全文;卡片可收合。

用詞一律「**已紀錄**」(不是「已處理」):只代表知悉留存。

**側邊欄未讀提示**(`DashboardReadState` + `DashboardSection` + `data-mark-read-url`):口語能力、時數/課表、異常回報、線上口語考試、解除配對結果、我的課表;公告欄另用 `AnnouncementReadState`。邀請管理只顯示待回覆數,對方回覆/過期不提示。

**首頁「審核進度」卡片**:只列**未完成**項目(口語能力非 `APPROVED`、已下課但未成為有效時數的課、自己的待處理通報/回報),可就地展開;與未讀提示是兩套計算。

### 4.8 私訊

`/matching/pairings/<id>/messages/`,僅配對雙方;`ACTIVE` 可發,`ENDED` 唯讀且不刪訊息(收在「過往對話紀錄」)。單則 ≤2000 字;開啟即標已讀。清單依最近活動排序,顯示未讀數與摘要。

### 4.9 時數、證明與匯出

**證明下載**(`tutoring/reporting.py`,ReportLab 疊字+pypdf 合併)

- 老師一律可下載;學生看計畫 `tutee_can_download_hours`。
- 老師可選合作計畫(只列實際帶過/有更正紀錄且有模板者),時數只算該計畫;學生固定用自己計畫(後端強制)。
- 本學期預設於結束後第 3 天 00:00 開放;`Semester.hours_download_opens_at`(學期設定可填)有值則以它為準(`hours_download_at`)。自訂範圍不可涵蓋未開放學期。預覽(inline)與下載共用表單。
- **版面**:老師版是**一份合併 PDF**——第 1 頁摘要、第 2 頁起時數明細(每頁 10 筆,頁碼接續);學生版只有一頁摘要。沒有「證明版本」選項。老師另有「明細欄位」勾選(日期/學生國籍/學生程度/時數,至少一項;馬里蘭老師的學生程度預設灰色不可選,後端也不列)。明細頁標題「輔導時數 / Tutoring Hours」,資訊卡的姓名過長時 15pt 不縮小,改成中文一行、英文依單字換行,卡片變高並把表格往下推。
- **摘要頁**:中文用 DFLiSongStd-W7、英文用 Helvetica Neue Condensed Bold(缺字回退 Liberation Serif);英文標題在第一個「of」後換成兩行;開頭「茲證明 / This certifies that」加姓名,學號只在明細頁;月份補零。位置與尺寸以 `certificate_pdf.py` 頂端與各 `draw_*` 的常數為準(如 `SIGNATURE_LINE_TOP`、`SIGNATURE_LINE_TOP_EN`、`SIGNATURE_IMAGE_DROP`),調整時中英文要分別看過預覽。
- 證明語言中/英擇一(民國紀年/西元);缺該語言文案就擋下。姓名例外:中英都有就「中 / 英」。
- **NTNU 老師版內文是寫死特例**(`is_ntnu_tutor`),只驗標題;其他分支要驗標題、`plan_name`、`activity_text`,兩者不可對調。
- 中西混排的粗體要用明確 `<font name=...>`,不能靠 `<b>`(中文會消失)。
- 私有字型、系戳 `assets/certificates/CSL stamp.png`、主任簽名 `assets/certificates/director_signature.png` 不進版控(`assets/certificates/` 被 `.gitignore`),部署時須另外放到正式站;缺字型回退 `TW-Kai.ttf`/Liberation Serif,缺系戳不蓋章,缺簽名只留空白簽名線。
- 產出的 PDF 只允許列印(`_restrict_copy_and_selection()`),只是閱讀器權限,不可宣稱防拷。
- **簽名與系戳只用系辦提供的檔案**(主任簽名檔去除白底後使用);不得自行產生或偽造,也不可換成別人的簽名。系戳壓在日期右側、簽名放在簽名線上,每一頁(含明細頁)日期旁都會蓋章。

**Admin 匯出**(`tutoring:export_excel`)

- 步驟:計畫與註冊狀態 → 老師/學生/特定使用者 → 學期或日期 → 欄位 → `.xlsx`/`.csv`(UTF-8 BOM)/`.pdf`。後端重驗對象與學期屬於該計畫,課程依學生計畫過濾。
- 「未註冊」列名冊上未 claimed 者(只有學號、姓名、身分、狀態)。
- 沒勾任何課程欄位(`EXPORT_SESSION_FIELD_KEYS`)時一人一列,否則一堂一列。

所有下載/預覽/匯出寫 `AuditLog`(預覽與下載事件分開)。

**行政更正 `HourAdjustment`**:只能正數;只影響證明總時數,不逐筆列出(僅 Admin 檔案頁可見);學期須整個落在下載範圍;只在 Django Admin 單筆新增/修改;不建假課程、沒有批次匯入。

### 4.10 上課文件

- `ClassDocument`:計畫必填、學期選填(須同計畫);PDF/Office/JPG/PNG ≤10 MB。Admin dashboard 可上傳/編輯/刪除(刪除不清 storage 實體檔),Django Admin 亦可。
- 可見範圍由 `class_documents_enabled` 決定,資格沿用 `tutor_can_serve_program()`;選單顯示由 context processor 提供。
- 下載走 `accounts:download_class_document`(寫稽核);Admin 不受資格與啟用限制。

### 4.11 公告欄

- `Announcement`:中英文內容都必填(各 ≤1000)、順序、顯示中。老師與學生看同一份,每則一張卡片。
- 新公告以每人的 `AnnouncementReadState` 判斷,點進分頁即消除(不寫 AuditLog)。
- 側邊欄排最上面,但登入預設分頁仍是「我的首頁」(由 URL hash 決定)。

### 4.12 返回原本位置

- 詳情頁「← 返回」用 `{% if nav_back %}{{ nav_back }}{% else %}預設{% endif %}`。
- `accounts/navigation.py`:`safe_back_url()` 只收站內相對路徑;`BackNavigationMiddleware` 讓帶 `back` 的 POST 回原頁(view 導向時自帶 query string 則不覆寫)。
- `page-memory.js` 自動附 `back` 並記捲動與 `<details>` 狀態(`data-no-back` 可排除)。**不可放寬 `no-store`。**
- `.app-shell .message-list` 為 sticky(`top: 94px`)。
- **新分頁列要帶 `data-page-param`/`data-page-current`/`data-page-total`**(`page-jump.js`;測試會掃描)。

## 5. 技術架構

### Runtime

Python 3.12、Django 5.2(`requirements.txt`)、PostgreSQL 18(本機 DB/USER 皆 `qiangqiang`)、psycopg、Pillow、ReportLab、pypdf、openpyxl。`Asia/Taipei`、`USE_TZ=True`。Server-rendered,無前端框架/REST/Node build;原生 JS + 單一 `static/css/app.css`。

### 目錄責任

```text
config/                  settings、root URL
accounts/                名冊/註冊/登入/Profile/Admin dashboard/公告/口試
accounts/services.py     名冊匯入、口試排程與結果
accounts/navigation.py   返回原位置
accounts/context_processors.py  全站 template context
tutoring/services.py     核心業務規則(新規則優先放這裡)
tutoring/reporting.py    PDF 與匯出
tutoring/richtext.py     審核意見 HTML 清理
*/management/            排程與 demo seed
templates/               dashboard 依角色拆 partial
static/js/               原生 JS
media/                   使用者上傳,不進版控
assets/fonts/            PDF 字型
tutoring/resources/      證明底圖
output/                  本機預覽,不進版控
```

### 主要 URL

`/` 登入;`/register/`、`/register/confirm/`、`/register/{tutor,tutee}/`;`/dashboard/`;`/profile/`;`/handbook/`;`/matching/...`;`/system-admin/`。

### 部署

見 `docs/DEPLOY.md`;正式站更新紀錄在 `docs/VM_UPDATE_WORKFLOW.md` §11。

## 6. 目前開發進度

見 `docs/PROGRESS.md`(快照,開發前先驗證)。

## 7. 程式碼慣例

### Python / Django

- `snake_case`/`PascalCase`;選項用 `TextChoices`。
- 規則放 service;view 管權限、表單、message、redirect;不要只寫在 template/JS。畫面隱藏之外伺服器端一定要擋。
- 狀態變更用 `@transaction.atomic`+`select_for_update()`;保留 `full_clean()` 與 DB constraint。
- 未授權資源多數回 404;角色頁可用 `role_required`。
- 重要行為寫稽核,一律 `AuditLog.record()`(不要 `objects.create`),metadata 不放密碼/答案。Django Admin 操作由 `accounts/signals.py` 自動鏡射,重複紀錄可接受。
- 用 `django.utils.timezone`;時數用 `Decimal`;刪除保守(多為 `PROTECT`)。

### UI / 文字

- 中英並列(中文主標、英文副標,長句換行);用「老師/學生」;必填錯誤「此欄位為必填欄位」。
- 沿用現有色票與 class,少用 inline style;JS 用 `data-*`,不加框架或 CDN。
- **站台 CSP 啟用 Trusted Types**:JS 不可寫入 `innerHTML` 等 HTML sink;改 JS 要在套用同一 CSP 的真實瀏覽器驗證。
- **`{# #}` 不能跨行**,多行註解用 `{% comment %}`。
- `.status-badge` 有上下不對稱 margin,放進 flex row 要歸零。
- 改靜態檔要更新 cache-busting query string。
- 配對前維持最小揭露,匿名 card/context 不可加姓名、學號、電話。

### Models / migrations

改 model 後:`makemigrations`、`migrate`、`makemigrations --check --dry-run`。不改既有 migration(尚未 commit 的除外);本機有資料時不要靠回滾重建。只支援 PostgreSQL。

### 測試與驗證

- 新規則在 `accounts/`、`tutoring/` 的 tests 加回歸;業務規則直接測 service,權限/畫面用 test client。
- 測試日期用相對時間。用真實相對時間建課的部分測試在午夜前後可能偶發失敗。
- PDF 改動要重新產生 `output/pdf/` 預覽、用 Poppler 轉圖人工檢查,暫存放 `tmp/pdfs/` 後刪除。
- Demo seed(僅 `DEBUG=True`):`seed_matching_demo --password`、`seed_v2_demo`、`seed_v2_time_demo`、`seed_admin_demo --password`(各 Admin 頁籤放資料,可重跑;`DEMO-TUTEE4` 留作現場配對展示;另建已結束學期供示範下載)。
- Lint:`ruff check .`(只開 `F`、`E9`;不要順手全庫重排版)。
- CI:`ruff`、`pip-audit`、migration check、`test`、`check --deploy`;不自動部署。

## 8. 文件維護

1. **本檔只寫現行規則。規則改變就直接改寫原條文**,不追加「日期+使用者要求」段落,不記測試數量、commit、cache-busting 版本、資料訂正;這些寫在 commit message 與 `docs/VM_UPDATE_WORKFLOW.md`。
2. 本檔保持在 80k 字元以內;單一功能超過約 3k 字元就移到 `docs/rules/`,這裡留摘要與指標。不用 `@` 匯入。
3. **不寫真實使用者姓名或學號**(repo 是 public)。
4. 同步時機:角色/配對/額度/簽到/時數規則 → 第 2–4 節;model/目錄/URL → 第 5 節;migration/測試 → `docs/PROGRESS.md`;部署 → `docs/DEPLOY.md`;資安 → `docs/SECURITY_CHECKLIST.md`。
5. 使用者新指示與本檔衝突時以指示為準,同一 session 內改文件與測試。大版本前整份重新盤點。

## 9. Agent 接手原則

1. 先讀相關 model/service/form/view/test 再改 template。
2. 不把 demo 帳密、真實名冊、證明檔、`.env`、DB dump 放進版控。
3. 不用 `git reset --hard`、不刪 DB、不重建 migrations、不清 media。
4. 交付時說明實作、測試、migration、已知限制;只做 UI mock 要明講。
