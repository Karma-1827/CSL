(() => {
  const links = Array.from(document.querySelectorAll("[data-dashboard-target]"));
  const panels = Array.from(document.querySelectorAll("[data-dashboard-panel]"));
  const pageHeading = document.querySelector("[data-dashboard-page-heading]");
  const pageKicker = document.querySelector("[data-dashboard-page-kicker]");
  const pageTitle = document.querySelector("[data-dashboard-page-title]");
  if (!links.length || !panels.length) return;

  const available = new Set(panels.map((panel) => panel.dataset.dashboardPanel));

  // 2026-09-25(使用者要求「使用者要點進來看過這個提示才會不見」):切到某個分頁時通知
  // 後端記錄已讀時間,並立刻移除側邊欄上的未讀數字徽章,不用等下次整頁重新載入。
  // 2026-10-03(使用者要求口語能力證明/輔導時數/異常回報也要有同樣的未讀提示)起,原本
  // 寫死只認「公告欄」的 markAnnouncementsRead() 已經改成通用版本——任何側邊欄連結只要
  // 帶 data-mark-read-url 屬性,切到該分頁時都會觸發同樣的「通知後端＋移除徽章」流程,
  // 不用再對每個新分類各寫一份幾乎相同的函式。
  const markedReadTargets = new Set();
  function markSectionRead(target) {
    if (markedReadTargets.has(target)) return;
    const link = links.find((item) => item.dataset.dashboardTarget === target && item.dataset.markReadUrl);
    if (!link) return;
    markedReadTargets.add(target);
    const prefix = "csrftoken=";
    const cookie = document.cookie.split(";").map((item) => item.trim()).find((item) => item.startsWith(prefix));
    const csrfToken = cookie ? decodeURIComponent(cookie.slice(prefix.length)) : "";
    fetch(link.dataset.markReadUrl, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRFToken": csrfToken },
    }).then(() => {
      link.querySelector("em")?.remove();
    }).catch(() => {});
  }

  function activate(target, options = {}) {
    const selected = available.has(target) ? target : "overview";
    markSectionRead(selected);
    panels.forEach((panel) => {
      const isSelected = panel.dataset.dashboardPanel === selected;
      panel.hidden = !isSelected;
      panel.classList.toggle("is-active", isSelected);
      panel.classList.toggle(
        "has-promoted-heading",
        isSelected && selected !== "overview"
      );
    });
    if (pageKicker && pageTitle) {
      if (selected === "overview") {
        pageKicker.textContent = pageHeading?.dataset.homeKicker || "HELLO";
        pageTitle.textContent = pageHeading.dataset.homeTitle || "你好！";
        pageHeading.classList.remove("is-section-heading");
      } else {
        const selectedPanel = panels.find((panel) => panel.dataset.dashboardPanel === selected);
        const sourceHeading = selectedPanel?.querySelector(":scope > .view-heading");
        const sourceKicker = sourceHeading?.querySelector(":scope > span");
        const sourceTitle = sourceHeading?.querySelector(":scope > h2");
        pageKicker.textContent = sourceKicker?.textContent?.trim() || "DASHBOARD";
        // Clone child nodes instead of copying innerHTML (2026-09-10 弱點掃描 Batch B):
        // this keeps the <small> bilingual subtitle markup intact without ever parsing an
        // HTML string, which is what CSP's require-trusted-types-for 'script' needs.
        if (sourceTitle) {
          pageTitle.replaceChildren(...Array.from(sourceTitle.childNodes, (node) => node.cloneNode(true)));
        } else {
          pageTitle.textContent = "";
        }
        pageHeading.classList.add("is-section-heading");
      }
    }
    links.forEach((link) => {
      const isSelected = link.dataset.dashboardTarget === selected;
      link.classList.toggle("is-active", isSelected);
      if (isSelected) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
    if (options.updateHistory !== false) history.replaceState(null, "", `#${selected}`);
    if (options.focus) {
      pageHeading?.scrollIntoView({ behavior: "auto", block: "start" });
    }
  }

  links.forEach((link) => {
    link.addEventListener("click", (event) => {
      if (!link.dataset.dashboardTarget) return;
      event.preventDefault();
      activate(link.dataset.dashboardTarget, { focus: true });
    });
  });

  window.addEventListener("hashchange", () => activate(location.hash.slice(1), { updateHistory: false }));

  document.querySelectorAll("[data-info-toggle]").forEach((button) => {
    const popover = button.parentElement?.querySelector("[data-info-popover]");
    if (!popover) return;
    button.addEventListener("click", () => {
      const willOpen = popover.hidden;
      document.querySelectorAll("[data-info-popover]").forEach((item) => { item.hidden = true; });
      document.querySelectorAll("[data-info-toggle]").forEach((item) => item.setAttribute("aria-expanded", "false"));
      popover.hidden = !willOpen;
      button.setAttribute("aria-expanded", String(willOpen));
    });
  });
  document.addEventListener("click", (event) => {
    if (event.target.closest?.(".info-popover-wrap")) return;
    document.querySelectorAll("[data-info-popover]").forEach((item) => { item.hidden = true; });
    document.querySelectorAll("[data-info-toggle]").forEach((item) => item.setAttribute("aria-expanded", "false"));
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    document.querySelectorAll("[data-info-popover]").forEach((item) => { item.hidden = true; });
    document.querySelectorAll("[data-info-toggle]").forEach((item) => item.setAttribute("aria-expanded", "false"));
  });


  // 2026-11-12:報名清單「安排」按鈕開啟小視窗(原生 <dialog>),「取消」關閉。
  document.querySelectorAll("[data-open-dialog]").forEach((button) => {
    button.addEventListener("click", () => {
      const dialog = document.getElementById(button.dataset.openDialog);
      if (dialog && typeof dialog.showModal === "function") dialog.showModal();
    });
  });
  document.querySelectorAll("dialog [data-close-dialog]").forEach((button) => {
    button.addEventListener("click", () => button.closest("dialog").close());
  });


  // 2026-11-12:「考試名單」按「編輯」後,全部考試時間與視訊連結切換成輸入框,由「儲存」一次送出。
  const examEditButton = document.querySelector("[data-exam-edit]");
  if (examEditButton) {
    examEditButton.addEventListener("click", () => {
      document.querySelectorAll("[data-exam-view]").forEach((item) => { item.hidden = true; });
      document.querySelectorAll("[data-exam-input]").forEach((item) => { item.hidden = false; });
      const save = document.querySelector("[data-exam-save]");
      if (save) save.hidden = false;
      examEditButton.hidden = true;
    });
  }

  const exportForm = document.querySelector(".data-export-form");
  if (exportForm) {
    const programSelect = exportForm.querySelector("[data-export-program]");
    const userPicker = exportForm.querySelector("[data-export-user-picker]");
    const userRows = Array.from(exportForm.querySelectorAll("[data-export-user-row]"));
    const userChecks = userRows.map((row) => row.querySelector('input[type="checkbox"]'));
    const selectedCount = exportForm.querySelector("[data-selected-user-count]");
    const audienceRadios = Array.from(exportForm.querySelectorAll('input[name="audience"]'));
    const registrationRadios = Array.from(exportForm.querySelectorAll('input[name="registration"]'));
    const userSearch = exportForm.querySelector("[data-export-user-search]");
    const periodRadios = Array.from(exportForm.querySelectorAll('input[name="period_mode"]'));
    const periodPanels = Array.from(exportForm.querySelectorAll("[data-export-period-panel]"));
    const semesterSelect = exportForm.querySelector("[data-export-semester]");
    const semesterOptions = semesterSelect ? Array.from(semesterSelect.options) : [];
    const semesterEmpty = exportForm.querySelector("[data-export-semester-empty]");
    const fieldChecks = Array.from(exportForm.querySelectorAll('input[name="export_fields"]'));
    const selectedFieldCount = exportForm.querySelector("[data-selected-field-count]");

    const currentAudience = () => audienceRadios.find((item) => item.checked)?.value || "tutors";
    const currentRegistration = () => registrationRadios.find((item) => item.checked)?.value || "all";
    const matchesRegistration = (row) => {
      const registration = currentRegistration();
      return registration === "all" || row.dataset.registration === registration;
    };
    const isInSelectedProgram = (row) => {
      const programId = programSelect?.value || "";
      return (row.dataset.programIds || "").split(/\s+/).includes(programId);
    };
    const matchesAudience = (row, audience = currentAudience()) => {
      if (audience === "tutors") return row.dataset.role === "TUTOR";
      if (audience === "tutees") return row.dataset.role === "TUTEE";
      return true;
    };
    const updateSelectedCount = () => {
      const count = userChecks.filter((input) => input.checked && !input.disabled).length;
      if (selectedCount) selectedCount.textContent = `${count} 位已選取 / selected`;
    };
    const updateUserRows = ({ syncAudienceSelection = false } = {}) => {
      const audience = currentAudience();
      const query = userSearch?.value.trim().toLocaleLowerCase() || "";
      userRows.forEach((row) => {
        const input = row.querySelector('input[type="checkbox"]');
        const inProgram = isInSelectedProgram(row) && matchesRegistration(row);
        const inAudience = matchesAudience(row, audience);
        const matchesSearch = !query || row.dataset.searchText.toLocaleLowerCase().includes(query);
        row.hidden = !inProgram || !inAudience || !matchesSearch;
        input.disabled = !inProgram;
        if (!inProgram) input.checked = false;
        if (syncAudienceSelection && audience !== "specific") {
          input.checked = inProgram && inAudience;
        }
      });
      if (userPicker) userPicker.open = true;
      updateSelectedCount();
    };
    const updateAudience = () => updateUserRows({ syncAudienceSelection: true });
    const updateProgramDependents = () => {
      const programId = programSelect?.value || "";
      updateUserRows({ syncAudienceSelection: currentAudience() !== "specific" });

      const matchingOptions = semesterOptions.filter((option) => {
        const optionProgram = option.dataset.programId;
        return optionProgram === programId || optionProgram === "shared";
      });
      semesterOptions.forEach((option) => {
        const enabled = matchingOptions.includes(option);
        option.hidden = !enabled;
        option.disabled = !enabled;
      });
      if (semesterSelect) {
        const currentIsAvailable = matchingOptions.some((option) => option.value === semesterSelect.value);
        semesterSelect.value = currentIsAvailable ? semesterSelect.value : (matchingOptions[0]?.value || "");
        semesterSelect.disabled = matchingOptions.length === 0;
      }
      if (semesterEmpty) semesterEmpty.hidden = matchingOptions.length > 0;
    };
    audienceRadios.forEach((radio) => radio.addEventListener("change", updateAudience));
    registrationRadios.forEach((radio) => radio.addEventListener("change", updateAudience));
    userChecks.forEach((input) => input.addEventListener("change", () => {
      const specific = audienceRadios.find((item) => item.value === "specific");
      if (specific) specific.checked = true;
      updateUserRows();
    }));
    userSearch?.addEventListener("input", () => updateUserRows());
    programSelect?.addEventListener("change", updateProgramDependents);
    exportForm.querySelector("[data-select-visible-users]")?.addEventListener("click", () => {
      const visibleChecks = userRows
        .filter((row) => !row.hidden)
        .map((row) => row.querySelector('input[type="checkbox"]'));
      const specific = audienceRadios.find((item) => item.value === "specific");
      if (specific) specific.checked = true;
      visibleChecks.forEach((input) => { input.checked = true; });
      updateUserRows();
    });
    exportForm.querySelector("[data-clear-export-users]")?.addEventListener("click", () => {
      const specific = audienceRadios.find((item) => item.value === "specific");
      if (specific) specific.checked = true;
      userChecks.forEach((input) => { input.checked = false; });
      updateUserRows();
    });
    const updatePeriod = () => {
      const selected = periodRadios.find((item) => item.checked)?.value || "semester";
      periodPanels.forEach((panel) => { panel.hidden = panel.dataset.exportPeriodPanel !== selected; });
    };
    periodRadios.forEach((radio) => radio.addEventListener("change", updatePeriod));
    const updateSelectedFieldCount = () => {
      const count = fieldChecks.filter((input) => input.checked).length;
      if (selectedFieldCount) selectedFieldCount.textContent = `${count} / ${fieldChecks.length} 欄已選取`;
    };
    fieldChecks.forEach((input) => input.addEventListener("change", updateSelectedFieldCount));
    exportForm.querySelector("[data-select-all-export-fields]")?.addEventListener("click", () => {
      fieldChecks.forEach((input) => { input.checked = true; });
      updateSelectedFieldCount();
    });
    exportForm.querySelector("[data-clear-export-fields]")?.addEventListener("click", () => {
      fieldChecks.forEach((input) => { input.checked = false; });
      updateSelectedFieldCount();
    });
    updateProgramDependents();
    updatePeriod();
    updateSelectedFieldCount();
  }

  document.querySelectorAll(".certificate-download-form").forEach((form) => {
    const versionRadios = Array.from(form.querySelectorAll('input[name="version"]'));
    const detailFields = form.querySelector("[data-certificate-detail-fields]");
    const summaryNote = form.querySelector("[data-certificate-summary-note]");
    const updateCertificateVersion = () => {
      const version = versionRadios.find((item) => item.checked)?.value || "summary";
      if (detailFields) detailFields.hidden = version !== "detailed";
      if (summaryNote) summaryNote.hidden = version === "detailed";
    };
    versionRadios.forEach((radio) => radio.addEventListener("change", updateCertificateVersion));
    updateCertificateVersion();
    // 馬里蘭老師版明細不列「學生程度」:選到馬里蘭時隱藏並取消勾選該欄位(伺服器端另會忽略)。
    const programSelect = form.querySelector('select[name="program"]');
    const levelCheckbox = form.querySelector('input[name="detail_fields"][value="level"]');
    const updateLevelField = () => {
      if (!programSelect || !levelCheckbox) return;
      const code = programSelect.selectedOptions[0]?.dataset.programCode;
      const hide = code === "MARYLAND";
      if (hide) levelCheckbox.checked = false;
      const holder = levelCheckbox.closest("label");
      if (holder) holder.hidden = hide;
    };
    programSelect?.addEventListener("change", updateLevelField);
    updateLevelField();
  });

  // 姓名更正:沒勾的項目,更正後姓名欄位停用並變淡;按「清空」(reset)後同步還原狀態。
  document.querySelectorAll("[data-name-correction-form]").forEach((form) => {
    const rows = Array.from(form.querySelectorAll("[data-name-correction-row]"));
    const sync = () => rows.forEach((row) => {
      const toggle = row.querySelector('input[type="checkbox"]');
      const field = row.querySelector('input[type="text"]');
      const on = Boolean(toggle?.checked);
      row.classList.toggle("is-off", !on);
      if (field) field.disabled = !on;
    });
    rows.forEach((row) => row.querySelector('input[type="checkbox"]')?.addEventListener("change", sync));
    form.addEventListener("reset", () => window.setTimeout(sync, 0));
    sync();
  });

  document.querySelectorAll("[data-searchable-user-select]").forEach((select) => {
    const wrapper = document.createElement("div");
    wrapper.className = "searchable-user-select";

    const search = document.createElement("input");
    search.type = "search";
    search.autocomplete = "off";
    search.placeholder = select.dataset.searchPlaceholder || "輸入姓名或學號 / Enter a name or student ID";
    search.setAttribute("aria-label", select.dataset.searchLabel || "搜尋使用者 / Search users");

    const status = document.createElement("small");
    status.className = "searchable-user-select-status";
    status.setAttribute("aria-live", "polite");

    const sourceOptions = Array.from(select.options, (option) => ({
      value: option.value,
      text: option.textContent.trim(),
      option: option.cloneNode(true),
    }));
    const emptyOption = sourceOptions.find((item) => !item.value);
    const userOptions = sourceOptions.filter((item) => item.value);

    const filterOptions = () => {
      const query = search.value.trim().toLocaleLowerCase();
      const selectedValue = select.value;
      const matches = userOptions.filter((item) => !query || item.text.toLocaleLowerCase().includes(query));
      const replacements = [];
      if (emptyOption) replacements.push(emptyOption.option.cloneNode(true));
      replacements.push(...matches.map((item) => item.option.cloneNode(true)));
      select.replaceChildren(...replacements);

      if (matches.some((item) => item.value === selectedValue)) {
        select.value = selectedValue;
      } else if (query && matches.length === 1) {
        select.value = matches[0].value;
      } else {
        select.value = "";
      }

      status.textContent = query
        ? `${matches.length} 筆符合 / ${matches.length} result${matches.length === 1 ? "" : "s"}`
        : `共 ${userOptions.length} 筆 / ${userOptions.length} total`;
    };

    select.parentNode.insertBefore(wrapper, select);
    wrapper.append(search, select, status);
    search.addEventListener("input", filterOptions);
    filterOptions();
  });

  // Django rotates the CSRF cookie after login. If another dashboard tab was already
  // open, its hidden token becomes stale even though the signed-in session is valid.
  // Refresh POST forms from the current same-origin cookie immediately before submit;
  // server-side CSRF validation remains fully enabled and authoritative.
  const currentCsrfToken = () => {
    const prefix = "csrftoken=";
    const cookie = document.cookie.split(";").map((item) => item.trim()).find((item) => item.startsWith(prefix));
    return cookie ? decodeURIComponent(cookie.slice(prefix.length)) : "";
  };
  document.querySelectorAll('form[method="post"]').forEach((form) => {
    form.addEventListener("submit", () => {
      const csrfField = form.querySelector('input[name="csrfmiddlewaretoken"]');
      const csrfToken = currentCsrfToken();
      if (csrfField && csrfToken) csrfField.value = csrfToken;
    });
  });

  // 出缺席頁籤:每張卡片內的「簽到 / 課堂紀錄」小分頁切換(純顯示切換)。
  document.querySelectorAll("[data-subtab-group]").forEach((group) => {
    const buttons = group.querySelectorAll("[data-subtab]");
    const panels = group.querySelectorAll("[data-subpanel]");
    buttons.forEach((button) => {
      button.addEventListener("click", () => {
        buttons.forEach((b) => b.classList.toggle("is-active", b === button));
        panels.forEach((p) => { p.hidden = p.dataset.subpanel !== button.dataset.subtab; });
      });
    });
  });

  activate(location.hash.slice(1) || "overview", { updateHistory: false });
})();
