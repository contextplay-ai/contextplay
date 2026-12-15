"use strict";

const byId = (id) => document.getElementById(id);
const scopeChoices = document.querySelectorAll('input[name="scope"]');
const edit = byId("use-edit");

function updateWalkthrough() {
  const scope = document.querySelector('input[name="scope"]:checked').value;
  const full = scope === "workflow";
  const instruction = edit.checked ? "Close the survey gate" : "Open the survey gate";
  byId("source-node").classList.toggle("active-node", full);
  byId("source-status").textContent = full ? "Runs from the tide board entry" : "Skipped";
  byId("demo-input").textContent = "06:40";
  byId("demo-result").textContent = instruction + " at 06:40.";
  byId("demo-summary").textContent = full ? "2 model calls · derives the tide time" : "1 model call · uses the supplied tide time";
  byId("demo-command").textContent = ".venv/bin/python scripts/replay.py langgraph " + scope +
    " --edit '" + instruction + "'";
}
for (const choice of scopeChoices) choice.addEventListener("change", updateWalkthrough);
edit.addEventListener("change", updateWalkthrough);

const tideOutput = "Open the survey gate at 06:40.";
const dispatchOutput = "Dispatch note: Reserve two Gasket kit GX-42 units.";
const frameworks = {
  langgraph: {
    title: "LangGraph", dependencies: "langgraph==1.3.3 langchain-core==1.9.5",
    detail: "A StateGraph passes the tide time to the writer node through graph state.",
    output: tideOutput, counts: "1 graph entry · 2 model entries · no tool calls.",
  },
  python: {
    title: "Python", dependencies: "",
    detail: "Two standard-library functions normalize the parcel contents and then format a shipping label.",
    output: "FRAGILE | Glass Laboratory Jars", counts: "2 model entries · no tool calls.",
  },
  langchain: {
    title: "LangChain", dependencies: "langchain==1.7.0 langchain-core==1.9.5",
    detail: "A runnable sequence passes the extracted tide time to the writer.",
    output: tideOutput, counts: "2 model entries · no tool calls.",
  },
  deepagents: {
    title: "Deep Agents", dependencies: "deepagents==0.7.53 langchain==1.7.0 langgraph==1.3.3 langchain-core==1.9.5",
    detail: "One native agent extracts the tide time. Another agent writes the gate instruction.",
    output: tideOutput, counts: "2 graph entries · 2 model entries · no tool calls.",
  },
  adk: {
    title: "Google ADK", dependencies: "google-adk==2.16.1",
    detail: "A sequential agent carries the reservation from the extractor to the writer through ADK session state.",
    output: dispatchOutput, counts: "3 agent entries · 2 model entries · no tool calls.",
  },
  crewai: {
    title: "CrewAI", dependencies: "crewai==1.15.52",
    detail: "A sequential crew passes the extraction task's result to the writer through task context. Use a separate environment if package requirements conflict.",
    output: dispatchOutput, counts: "1 graph entry · 2 agent entries · 2 task entries · 2 model entries · no tool calls.",
  },
};
const frameworkButtons = document.querySelectorAll("[data-track]");
function showFramework(track) {
  const framework = frameworks[track];
  const script = "examples/" + track + "/standalone/chain.py";
  const command = ".venv-demo/bin/python ";
  const profile = track === "python" ? "--config examples/python/standalone/observe.yaml python" : track;
  byId("framework-title").textContent = framework.title;
  byId("framework-detail").textContent = framework.detail;
  byId("framework-output").textContent = framework.output;
  byId("framework-counts").textContent = framework.counts;
  byId("framework-command").textContent = [
    "uv pip install --python .venv-demo/bin/python ." + (framework.dependencies ? " " + framework.dependencies : ""),
    command + script,
    command + "scripts/observe.py " + profile + " " + script,
  ].join("\n");
  for (const button of frameworkButtons) button.setAttribute("aria-pressed", String(button.dataset.track === track));
}
for (const button of frameworkButtons) button.addEventListener("click", () => showFramework(button.dataset.track));

const search = byId("search-dialog");
const searchQuery = byId("search-query");
const searchResults = byId("search-results");
const searchItems = Array.from(document.querySelectorAll("[data-search]"), (section) => {
  const [title, description] = section.dataset.search.split("|");
  return { title, description, target: section.id, terms: section.textContent.toLowerCase() };
});
for (const [track, item] of Object.entries(frameworks)) {
  searchItems.push({
    title: item.title + " chain", description: item.detail, target: "frameworks", track,
    terms: (track + " " + item.dependencies + " " + item.output + " " + item.detail).toLowerCase(),
  });
}

function populateSearch() {
  searchResults.replaceChildren();
  const query = searchQuery.value.trim().toLowerCase();
  const terms = query.split(/\s+/).filter(Boolean);
  const matches = (terms.length ? searchItems.filter((item) => {
    const text = (item.title + " " + item.description).toLowerCase() + " " + item.terms;
    return terms.every((term) => text.includes(term));
  }) : searchItems.slice(0, 6)).sort((first, second) =>
    Number(second.title.toLowerCase().includes(query)) - Number(first.title.toLowerCase().includes(query))
  );
  for (const item of matches) {
    const li = document.createElement("li");
    const link = document.createElement("a");
    link.href = "#" + item.target;
    link.textContent = item.title;
    const description = document.createElement("small");
    description.textContent = item.description;
    link.append(description);
    link.addEventListener("click", () => {
      if (item.track) showFramework(item.track);
      search.close();
    });
    li.append(link);
    searchResults.append(li);
  }
  byId("search-status").textContent = matches.length
    ? matches.length + (matches.length === 1 ? " result" : " results")
    : "No matching docs.";
}

function showSearch() {
  if (!search.open) search.showModal();
  populateSearch();
  searchQuery.focus();
}
byId("open-search").addEventListener("click", showSearch);
byId("close-search").addEventListener("click", () => search.close());
searchQuery.addEventListener("input", populateSearch);
searchQuery.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.preventDefault();
    search.close();
  }
  if (event.key === "ArrowDown") {
    const first = searchResults.querySelector("a");
    if (first) {
      event.preventDefault();
      first.focus();
    }
  }
});
document.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    showSearch();
  }
});

const nav = byId("docs-nav");
const navButton = byId("toggle-nav");
const navLinks = nav.querySelectorAll("a");
function setMenu(open) {
  nav.classList.toggle("open", open);
  navButton.setAttribute("aria-expanded", String(open));
}
navButton.addEventListener("click", () => setMenu(!nav.classList.contains("open")));
for (const link of navLinks) link.addEventListener("click", () => setMenu(false));
function markLocation() {
  const locationHash = window.location.hash || "#overview";
  for (const link of navLinks) {
    if (link.hash === locationHash) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  }
}
markLocation();
window.addEventListener("hashchange", markLocation);

for (const button of document.querySelectorAll(".copy")) {
  button.addEventListener("click", async () => {
    const code = button.parentElement.querySelector("code");
    try {
      await navigator.clipboard.writeText(code.textContent);
      button.textContent = "Copied";
      byId("copy-status").textContent = "Command copied.";
      window.setTimeout(() => { button.textContent = "Copy"; }, 1200);
    } catch {
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(code);
      selection.removeAllRanges();
      selection.addRange(range);
      byId("copy-status").textContent = "Command selected. Copy it with your keyboard.";
    }
  });
}
