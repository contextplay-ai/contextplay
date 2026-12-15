"use strict";

const filter = document.getElementById("guide-filter");
const count = document.getElementById("guide-count");
const entries = [...document.querySelectorAll(".catalog li")].map((element) => ({
  element,
  title: element.textContent.toLowerCase(),
}));
filter.closest(".catalog-search").hidden = false;

function filterGuides() {
  const words = filter.value.toLowerCase().trim().split(/\s+/);
  let visible = 0;
  for (const { element, title } of entries) {
    const matches = words.every((word) => title.includes(word));
    element.hidden = !matches;
    if (matches) visible++;
  }
  count.textContent = visible === 1 ? "1 guide" : visible + " guides";
}

filter.addEventListener("input", filterGuides);
filterGuides();
