"use strict";

(() => {
  const popup = document.createElement("div");
  popup.id = "control-help";
  popup.className = "control-help";
  popup.setAttribute("role", "tooltip");
  popup.hidden = true;
  document.body.append(popup);

  function decorate(root) {
    for (const label of root.querySelectorAll("label[data-help]")) {
      const text = [...label.childNodes].filter(node => node.nodeType === Node.TEXT_NODE || node.nodeName === "CODE")
        .map(node => node.textContent.trim()).filter(Boolean).join(" ");
      const field = document.createElement("div");
      field.className = "help-field";
      const button = document.createElement("button");
      button.className = "help-trigger";
      button.type = "button";
      button.setAttribute("aria-label", "Aiuto per " + text);
      button.textContent = "?";
      button.dataset.help = label.dataset.help;
      delete label.dataset.help;
      label.before(field);
      field.append(label, button);
    }
  }
  window.inferenceHelp = decorate;
  decorate(document);

  let active;
  let pinned = false;
  let hideTimer;
  const targetHelp = target => target?.closest?.("[data-help]");

  function describedBy(target, include) {
    const ids = (target.getAttribute("aria-describedby") || "").split(/\s+/).filter(id => id && id !== popup.id);
    if (include) ids.push(popup.id);
    if (ids.length) target.setAttribute("aria-describedby", ids.join(" "));
    else target.removeAttribute("aria-describedby");
  }

  function hide() {
    clearTimeout(hideTimer);
    if (active) describedBy(active, false);
    popup.hidden = true;
    active = null;
    pinned = false;
  }

  function position() {
    if (!active?.getClientRects().length) {
      hide();
      return;
    }
    const anchor = active.getBoundingClientRect();
    const space = 8;
    const width = document.documentElement.clientWidth;
    const height = document.documentElement.clientHeight;
    if (anchor.bottom <= 0 || anchor.top >= height || anchor.right <= 0 || anchor.left >= width) {
      hide();
      return;
    }
    const left = Math.min(Math.max(space, anchor.left), width - popup.offsetWidth - space);
    const below = anchor.bottom + space;
    const top = below + popup.offsetHeight < height
      ? below : Math.max(space, anchor.top - popup.offsetHeight - space);
    popup.style.left = left + "px";
    popup.style.top = top + "px";
  }

  function show(target, pin = false) {
    if (active !== target) hide();
    clearTimeout(hideTimer);
    active = target;
    pinned ||= pin;
    (target.closest("dialog[open]") || document.body).append(popup);
    popup.textContent = target.dataset.help;
    popup.hidden = false;
    describedBy(target, true);
    position();
  }

  function leave() {
    if (!pinned && document.activeElement !== active) hideTimer = setTimeout(hide, 180);
  }

  document.addEventListener("pointerover", event => {
    const target = targetHelp(event.target);
    if (event.pointerType === "mouse" && target && !pinned) show(target);
  });
  document.addEventListener("pointerout", event => {
    if (active && targetHelp(event.target) === active && targetHelp(event.relatedTarget) !== active) leave();
  });
  popup.addEventListener("pointerenter", () => clearTimeout(hideTimer));
  popup.addEventListener("pointerleave", leave);
  document.addEventListener("focusin", event => {
    const target = targetHelp(event.target);
    if (target) show(target);
  });
  document.addEventListener("focusout", event => {
    if (targetHelp(event.target) === active) hide();
  });
  document.addEventListener("click", event => {
    const trigger = event.target.closest?.(".help-trigger");
    if (trigger) {
      if (active === trigger && pinned) hide();
      else show(trigger, true);
    } else if (!popup.contains(event.target)) hide();
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && active) {
      event.preventDefault();
      event.stopPropagation();
      hide();
    }
  }, true);
  window.addEventListener("hashchange", hide);
  window.addEventListener("resize", () => { if (active) position(); });
  window.addEventListener("scroll", () => { if (active) position(); }, true);
})();
