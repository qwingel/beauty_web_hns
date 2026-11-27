const currentMatch = document.querySelector("#current-match");
const matchUpdateError = document.querySelector("#match-update-error");
let lastMatchHTML = null;

async function refreshCurrentMatch() {
    if (!document.hidden) {
        try {
            const response = await fetch(currentMatch.dataset.refreshUrl);
            if (!response.ok) {
                throw new Error("Match update failed");
            }
            const html = await response.text();
            if (html !== lastMatchHTML && !currentMatch.contains(document.activeElement)) {
                currentMatch.innerHTML = html;
                lastMatchHTML = html;
            }
            matchUpdateError.hidden = true;
        } catch {
            matchUpdateError.hidden = false;
        }
    }
    setTimeout(refreshCurrentMatch, 5000);
}

setTimeout(refreshCurrentMatch, 5000);
