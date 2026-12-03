const verificationPanel = document.getElementById('verification-panel');
const frameImage = document.getElementById('verification-frame');
let currentToken = '';

async function verificationRequest(payload) {
  const response = await fetch('/verification', {
    method: 'POST', headers: {'Content-Type': 'application/json', 'X-UI-Token': TOKEN}, body: JSON.stringify(payload)
  });
  if (!response.ok) throw new Error('Verification view unavailable');
  return response.json();
}
function hideVerification() {
  verificationPanel.hidden = true;
  currentToken = '';
  frameImage.removeAttribute('src');
}
async function refreshVerification() {
  try {
    const frame = await verificationRequest({});
    if (frame.image) {
      const image = new Image();
      image.src = 'data:image/jpeg;base64,' + frame.image;
      await image.decode();
      frameImage.src = image.src;
      currentToken = frame.token;
      document.getElementById('verification-site').textContent = 'Complete the prompt from ' + frame.host + ' here.';
      verificationPanel.hidden = false;
    } else hideVerification();
  } catch {
    hideVerification();
  } finally {
    setTimeout(refreshVerification, document.hidden ? 2500 : 850);
  }
}
let pendingInput = Promise.resolve();
function sendVerificationInput(input) {
  const token = currentToken;
  if (token) pendingInput = pendingInput.then(() => verificationRequest({...input, token})).catch(hideVerification);
}
frameImage.addEventListener('click', event => {
  frameImage.focus();
  const rect = frameImage.getBoundingClientRect();
  const x = Math.floor((event.clientX - rect.left) * 1000 / rect.width);
  const y = Math.floor((event.clientY - rect.top) * 700 / rect.height);
  sendVerificationInput({action: 'click', x, y});
});
frameImage.addEventListener('keydown', event => {
  if (event.key === 'Escape') { frameImage.blur(); return; }
  const key = event.key === ' ' ? 'Space' : event.key === 'Tab' && event.shiftKey ? 'Shift+Tab' : event.key;
  if (event.metaKey || event.ctrlKey || event.altKey) return;
  if (key.length === 1) {
    event.preventDefault();
    sendVerificationInput({action: 'text', text: key});
    return;
  }
  if (['Tab', 'Shift+Tab', 'Space', 'Enter', 'ArrowDown', 'ArrowUp', 'PageDown', 'PageUp', 'Backspace', 'Delete'].includes(key)) {
    event.preventDefault();
    sendVerificationInput({action: 'key', key});
  }
});
refreshVerification();
