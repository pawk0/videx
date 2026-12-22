// Record pickers and bulk selection for the catalog. Everything here is an enhancement:
// without it, picker fields still accept typed record numbers and checkboxes still submit.
(() => {
  "use strict";

  const clearPicks = (except) => {
    for (const box of document.querySelectorAll(".picks")) {
      if (box !== except) box.replaceChildren();
    }
  };

  const choose = (button) => {
    const picker = button.closest(".picker");
    const input = picker.querySelector("input");
    if (input.hasAttribute("data-multiple")) {
      const parts = input.value.split(",").map((part) => part.trim());
      parts[parts.length - 1] = button.dataset.value;
      input.value = parts.filter(Boolean).join(", ") + ", ";
    } else {
      input.value = button.dataset.value;
    }
    clearPicks(null);
    input.focus();
  };

  document.addEventListener("click", (event) => {
    const button = event.target.closest(".picks button[data-value]");
    if (button) {
      choose(button);
      return;
    }
    const picker = event.target.closest(".picker");
    clearPicks(picker ? picker.querySelector(".picks") : null);
  });

  document.addEventListener("keydown", (event) => {
    const picker = event.target.closest(".picker");
    if (!picker) return;
    const buttons = [...picker.querySelectorAll(".picks button")];
    const index = buttons.indexOf(event.target);
    if (event.key === "Escape") {
      clearPicks(null);
      picker.querySelector("input").focus();
    } else if (event.key === "ArrowDown" && buttons.length) {
      event.preventDefault();
      buttons[Math.min(index + 1, buttons.length - 1)].focus();
    } else if (event.key === "ArrowUp" && index >= 0) {
      event.preventDefault();
      if (index === 0) picker.querySelector("input").focus();
      else buttons[index - 1].focus();
    }
  });

  // A new video's name: switch between the tidied name (with any edits) and the filename as is.
  document.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-swap-name]");
    if (!button) return;
    const input = button.form.elements.namedItem("name");
    [input.value, button.dataset.swapName] = [button.dataset.swapName, input.value];
    button.textContent = button.classList.toggle("swapped") ? "Tidied name" : "Name as in file";
    input.focus();
  });

  // Bulk selection: a header checkbox toggles every row; a label counts the selection.
  const updateCount = (form) => {
    const label = form.querySelector("[data-selected-count]");
    if (!label) return;
    const count = form.querySelectorAll("input[name=file]:checked").length;
    label.textContent = count
      ? `${count} file${count === 1 ? "" : "s"} selected`
      : "Select files to change them together.";
  };

  document.addEventListener("change", (event) => {
    const target = event.target;
    const form = target.form;
    if (!form || form.id !== "bulk") return;
    if (target.matches("[data-select-all]")) {
      for (const box of form.querySelectorAll("input[name=file]")) box.checked = target.checked;
    }
    updateCount(form);
  });
})();
