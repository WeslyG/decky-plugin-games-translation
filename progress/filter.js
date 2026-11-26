const query = document.querySelector("#search");
const status = document.querySelector("#status");
const count = document.querySelector("#visible-count");
const empty = document.querySelector("#empty");
const rows = Array.from(document.querySelectorAll("tbody tr"), row => ({
  row,
  title: row.firstElementChild.textContent.toLocaleLowerCase("ru"),
}));

const initial = new URLSearchParams(location.search);
query.value = initial.get("q") ?? "";
const state = initial.get("status") ?? "";
if (Array.from(status.options).some(option => option.value === state)) status.value = state;

function filter() {
  const text = query.value.trim().toLocaleLowerCase("ru");
  let visible = 0;
  for (const { row, title } of rows) {
    const matches = title.includes(text) && (!status.value || row.dataset.state === status.value);
    row.hidden = !matches;
    if (matches) visible++;
  }
  count.textContent = visible + " в списке";
  empty.hidden = visible > 0;
  const params = new URLSearchParams();
  if (query.value.trim()) params.set("q", query.value.trim());
  if (status.value) params.set("status", status.value);
  history.replaceState(null, "", location.pathname + (params.size ? "?" + params : ""));
}

query.addEventListener("input", filter);
status.addEventListener("change", filter);
filter();
