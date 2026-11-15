const reviewForm = document.querySelector("#review-form");
let activeExtractions = 0;

for (const form of document.querySelectorAll("[data-extraction-form]")) {
  const fileInput = form.elements.document;
  const button = form.querySelector("button");
  const status = form.querySelector("[data-import-status]");
  const warnings = form.querySelector("[data-import-warnings]");
  const preview = form.querySelector("[data-preview]");
  let previewUrl;

  fileInput.addEventListener("change", () => {
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    const file = fileInput.files[0];
    const previewTypes = ["image/png", "image/jpeg", "application/pdf"];
    previewUrl = file && previewTypes.includes(file.type) ? URL.createObjectURL(file) : null;
    if (previewUrl) preview.href = previewUrl;
    else preview.removeAttribute("href");
    preview.hidden = !previewUrl;
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const body = new FormData(form);
    activeExtractions += 1;
    button.disabled = true;
    for (const action of reviewForm.querySelectorAll("button[type=submit]")) action.disabled = true;
    fileInput.disabled = true;
    status.hidden = false;
    status.removeAttribute("data-error");
    status.textContent = "문항을 읽는 중입니다…";
    warnings.replaceChildren();
    warnings.hidden = true;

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
        if (field) field.value = row.value;
      }
      for (const warning of data.warnings) {
        const item = document.createElement("li");
        item.textContent = warning;
        warnings.append(item);
      }
      warnings.hidden = !data.warnings.length;
      status.textContent = data.rows.length + "개 문항을 가져왔습니다. 아래에서 원본과 대조해 주세요.";
    } catch (error) {
      status.dataset.error = "";
      status.textContent = error instanceof TypeError
        ? "자동 추출에 연결하지 못했습니다. 다시 시도하거나 직접 입력해 주세요."
        : error.message;
    } finally {
      activeExtractions -= 1;
      button.disabled = false;
      fileInput.disabled = false;
      if (!activeExtractions) {
        for (const action of reviewForm.querySelectorAll("button[type=submit]")) action.disabled = false;
      }
    }
  });
}

for (const group of document.querySelectorAll("[data-answer-group]")) {
  const fields = [...group.querySelectorAll("input")];
  fields[0].addEventListener("paste", (event) => {
    const answer = event.clipboardData.getData("text").normalize("NFKC").trim();
    // Only a complete row is split, leaving shorter multi-choice values intact.
    if (fields.length !== 5 || !/^[0-5]{5}$/.test(answer)) return;
    event.preventDefault();
    for (const [index, field] of fields.entries()) field.value = answer[index];
    const nextGroup = group.nextElementSibling;
    (nextGroup?.querySelector("input") ?? fields.at(-1)).focus();
  });
}

for (const button of document.querySelectorAll("[data-copy]")) {
  button.addEventListener("click", async () => {
    const input = document.getElementById(button.dataset.copy);
    const status = document.querySelector("[data-copy-status]");
    try {
      await navigator.clipboard.writeText(input.value);
      status.textContent = "학생 제출 링크를 복사했습니다.";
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
