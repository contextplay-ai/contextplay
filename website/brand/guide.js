"use strict";

const index = document.querySelector(".index");
const announcer = document.querySelector("#announcer");
let illustrationReplay = 0;

index.addEventListener("click", (event) => {
  if (event.target.closest("a")) {
    index.open = false;
  }
});

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && index.open) {
    index.open = false;
    index.querySelector("summary").focus();
  }
});

document.addEventListener("click", (event) => {
  if (!index.contains(event.target)) {
    index.open = false;
  }
});

function announce(message) {
  announcer.textContent = message;
}

async function copyValue(button) {
  const value = button.dataset.copy;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(value);
    } else {
      const field = document.createElement("textarea");
      field.value = value;
      field.className = "sr-only";
      document.body.append(field);
      field.select();
      const copied = document.execCommand("copy");
      field.remove();
      button.focus();
      if (!copied) throw new Error("Clipboard unavailable");
    }
    button.textContent = "Copied";
    announce(`Copied ${value}`);
  } catch {
    button.textContent = "Select hex";
    const selection = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(button.previousElementSibling);
    selection.removeAllRanges();
    selection.addRange(range);
    announce(`Hex code ${value} selected for copying`);
  }
  window.setTimeout(() => { button.textContent = "Copy"; }, 1500);
}

function playIllustration() {
  const image = document.querySelector("#context-illustration");
  const source = image.dataset.source ?? image.getAttribute("src");
  image.dataset.source = source;
  const url = new URL(source, document.baseURI);
  illustrationReplay += 1;
  if (["http:", "https:", "file:"].includes(url.protocol)) {
    url.searchParams.set("play", illustrationReplay);
  }
  url.hash = "replay";
  if (image.src !== url.href) {
    image.src = url.href;
  }
  image.getAnimations().forEach((animation) => animation.cancel());
  image.animate(
    [{ opacity: 0.86, transform: "scale(.986)" }, { opacity: 1, transform: "scale(1)" }],
    { duration: 490, easing: "cubic-bezier(.2,.7,.2,1)" },
  );
}

function playMark() {
  const mark = document.querySelector("#motion-logo");
  mark.classList.remove("mark-playing");
  // Resolve the resting geometry before applying the same animation again.
  mark.getBoundingClientRect();
  mark.classList.add("mark-playing");
}

document.querySelectorAll("[data-replay]").forEach((button) => {
  button.hidden = false;
  button.addEventListener("click", () => {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      announce("Showing the assembled image");
      return;
    }
    if (button.dataset.replay === "illustration") {
      playIllustration();
    } else {
      playMark();
    }
    announce("Animation replayed");
  });
});

document.querySelectorAll("[data-copy]").forEach((button) => {
  button.hidden = false;
  button.addEventListener("click", () => copyValue(button));
});

const specimen = document.querySelector("#type-preview");
const typeface = document.querySelector("#typeface");
const typing = document.querySelector("#type-input");
typeface.closest("label").hidden = false;
typing.closest("label").hidden = false;
typeface.addEventListener("change", () => { specimen.dataset.face = typeface.value; });
typing.addEventListener("input", () => { specimen.textContent = typing.value || "What changed?"; });
