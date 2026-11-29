const reviewForm = document.querySelector("#review-form");
let activeExtractions = 0;

if (reviewForm) {
  for (const unitField of reviewForm.querySelectorAll("[data-review-unit]")) {
    const unit = unitField.querySelector("select");
    const newUnit = unitField.querySelector("[data-new-unit]");
    const syncUnit = () => {
      newUnit.hidden = unit.value !== "new";
      newUnit.querySelector("input").disabled = newUnit.hidden;
    };
    unit.addEventListener("change", syncUnit);
    syncUnit();
  }

  reviewForm.addEventListener("submit", (event) => {
    if (event.submitter?.value !== "resize") return;
    const originalCount = Number(reviewForm.dataset.questionCount);
    const newCount = reviewForm.elements.question_count.valueAsNumber;
    if (newCount < originalCount && !window.confirm(`${newCount + 1}번부터 ${originalCount}번까지의 문항을 삭제할까요?`)) {
      event.preventDefault();
    }
  });
}

for (const form of document.querySelectorAll("[data-extraction-form]")) {
  const pasteArea = form.elements.table_text;
  const button = form.querySelector("button[type=submit]");
  const clear = form.querySelector("[data-clear-paste]");
  const status = form.querySelector("[data-import-status]");
  const warnings = form.querySelector("[data-import-warnings]");
  const preview = form.querySelector("[data-preview]");
  const previewImage = preview.querySelector("img");
  let pastedImage;
  let previewUrl;

  function setImage(file) {
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    pastedImage = file;
    previewUrl = file ? URL.createObjectURL(file) : null;
    if (previewUrl) {
      preview.href = previewUrl;
      previewImage.src = previewUrl;
    } else {
      preview.removeAttribute("href");
      previewImage.removeAttribute("src");
    }
    preview.hidden = !previewUrl;
    clear.hidden = !pastedImage && !pasteArea.value.trim();
  }

  function showStatus(message, error = false) {
    status.textContent = message;
    status.hidden = !message;
    status.toggleAttribute("data-error", error);
    warnings.replaceChildren();
    warnings.hidden = true;
  }

  pasteArea.addEventListener("paste", (event) => {
    const clipboard = event.clipboardData;
    if (pasteArea.readOnly || !clipboard) return;
    const files = clipboard.files.length ? [...clipboard.files] : [...(clipboard.items ?? [])]
      .filter((item) => item.kind === "file")
      .map((item) => item.getAsFile())
      .filter(Boolean);
    const images = files.filter((file) => ["image/png", "image/jpeg"].includes(file.type));
    if (!images.length && clipboard.getData("text/plain")) return;
    event.preventDefault();
    if (images.length !== 1) {
      showStatus("표의 텍스트나 PNG·JPG 이미지 한 장을 붙여넣으세요.", true);
      return;
    }
    pasteArea.value = "";
    setImage(images[0]);
    showStatus("이미지를 붙여넣었습니다.");
  });

  pasteArea.addEventListener("input", () => {
    if (pastedImage) setImage(null);
    clear.hidden = !pasteArea.value.trim();
    showStatus("");
  });

  clear.addEventListener("click", () => {
    pasteArea.value = "";
    setImage(null);
    showStatus("");
    pasteArea.focus();
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (button.disabled) return;
    if (!pastedImage && !pasteArea.value.trim()) {
      showStatus("먼저 표를 붙여넣으세요.", true);
      pasteArea.focus();
      return;
    }
    const body = new FormData(form);
    if (pastedImage) body.set("document", pastedImage);
    activeExtractions += 1;
    button.disabled = true;
    clear.disabled = true;
    for (const action of reviewForm.querySelectorAll("button[type=submit]")) action.disabled = true;
    pasteArea.readOnly = true;
    showStatus("문항을 읽는 중입니다…");

    try {
      const response = await fetch(form.action, {
        method: "POST",
        body,
        headers: { Accept: "application/json" },
        redirect: "error",
      });
      if (!response.headers.get("Content-Type")?.includes("application/json")) {
        throw new Error("자동 추출 요청을 확인해 주세요. 필요하면 다시 로그인해 주세요.");
      }
      const data = await response.json();
      if (!response.ok) throw new Error(data.error);
      const prefix = form.dataset.prefix;
      for (const row of data.rows) {
        const field = reviewForm.elements.namedItem(prefix + "_" + row.number);
        if (!field) continue;
        field.value = row.value;
        if (prefix === "unit") {
          reviewForm.elements.namedItem("new_unit_" + row.number).value = row.new_unit ?? "";
          field.dispatchEvent(new Event("change"));
        }
      }
      for (const warning of data.warnings) {
        const item = document.createElement("li");
        item.textContent = warning;
        warnings.append(item);
      }
      warnings.hidden = !data.warnings.length;
      status.textContent = data.rows.length + "개 문항을 가져왔습니다. 아래에서 원본과 대조해 주세요.";
      if (data.rows.some((row) => row.new_unit)) {
        status.textContent += " 새 단원은 저장할 때 단원 목록에 추가됩니다.";
      }
    } catch (error) {
      showStatus(error instanceof TypeError
        ? "자동 추출에 연결하지 못했습니다. 다시 시도하거나 직접 입력해 주세요."
        : error.message, true);
    } finally {
      activeExtractions -= 1;
      button.disabled = false;
      clear.disabled = false;
      pasteArea.readOnly = false;
      if (!activeExtractions) {
        for (const action of reviewForm.querySelectorAll("button[type=submit]")) action.disabled = false;
      }
    }
  });
}

const answerGroups = [...document.querySelectorAll("[data-answer-group]")];
for (const [index, field] of answerGroups.entries()) {
  field.addEventListener("paste", (event) => {
    const pasted = event.clipboardData.getData("text").normalize("NFKC").trim();
    const groups = pasted.split(/\r\n?|\n|,/).map((group) => group.trim());
    if (groups.length < 2 || index + groups.length > answerGroups.length || groups.some((group) => !group)) return;
    event.preventDefault();
    for (const [offset, group] of groups.entries()) answerGroups[index + offset].value = group;
    const next = index + groups.length;
    if (next < answerGroups.length) answerGroups[next].focus();
  });
}

for (const button of document.querySelectorAll("[data-copy]")) {
  button.addEventListener("click", async () => {
    const input = document.getElementById(button.dataset.copy);
    const status = button.closest(".share").querySelector("[data-copy-status]");
    try {
      await navigator.clipboard.writeText(input.value);
      status.textContent = button.dataset.copyMessage || "학생 제출 링크를 복사했습니다.";
    } catch {
      input.focus();
      input.select();
      status.textContent = "선택한 링크를 복사해 주세요.";
    }
  });
}

for (const form of document.querySelectorAll("[data-confirm]")) {
  form.addEventListener("submit", (event) => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  });
}
