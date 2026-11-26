const dialog = document.querySelector("#screenshot-preview");
const fullImage = dialog.querySelector("img");
let opener;

for (const link of document.querySelectorAll("[data-preview]")) {
  link.addEventListener("click", event => {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    opener = link;
    fullImage.alt = link.querySelector("img").alt;
    fullImage.src = link.href;
    dialog.showModal();
  });
}

dialog.addEventListener("click", event => {
  if (event.target === dialog) dialog.close();
});
dialog.addEventListener("close", () => {
  fullImage.removeAttribute("src");
  opener?.focus();
});
