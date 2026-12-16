"use strict";

const index = document.querySelector(".index");
const announcer = document.querySelector("#announcer");
let replayCount = 0;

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

function restartImage(image) {
  const source = image.dataset.source ?? image.getAttribute("src");
  image.dataset.source = source;
  const url = new URL(source, document.baseURI);
  replayCount += 1;
  if (url.protocol === "data:") {
    // Change the SVG bytes so browsers restart animation even when the source is embedded.
    const separator = url.pathname.indexOf(",");
    const mediaType = url.pathname.slice(0, separator);
    const payload = url.pathname.slice(separator + 1);
    const replayComment = `<!-- replay ${replayCount} -->`;
    const refreshed = mediaType.endsWith(";base64")
      ? btoa(atob(decodeURIComponent(payload)) + replayComment)
      : payload + encodeURIComponent(replayComment);
    image.src = `data:${mediaType},${refreshed}#replay`;
    return;
  }
  url.searchParams.set("play", replayCount);
  url.hash = "replay";
  image.src = url.href;
}

function playIllustration() {
  const image = document.querySelector("#context-illustration");
  restartImage(image);
  image.getAnimations().forEach((animation) => animation.cancel());
  image.animate(
    [{ opacity: 0.86, transform: "scale(.986)" }, { opacity: 1, transform: "scale(1)" }],
    { duration: 490, easing: "cubic-bezier(.2,.7,.2,1)" },
  );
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
      restartImage(document.querySelector("#motion-logo"));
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
