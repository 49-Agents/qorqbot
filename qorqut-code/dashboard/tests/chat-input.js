'use strict';
// Shared by the chat tests. On a device with a mouse the chat's text line and buttons show only while the pointer is over the
// chat (js/chat-view.js, tuck), and they slide in. A test that types or measures there points at the chat first and waits until
// the line stands at its full height. `chat` narrows this to one chat when the page has more than one.
async function openChatInput(page, chat = '') {
  await page.locator(`${chat} .gchat-scroll`).hover();
  await page.waitForFunction(selector => {
    const form = document.querySelector(selector);
    return !form.classList.contains('gchat-composer-tucked') && form.querySelector('textarea').offsetHeight >= 36
      && !form.getAnimations({subtree: true}).some(animation => animation instanceof CSSTransition && animation.playState !== 'finished');
  }, `${chat} .gchat-composer`);
}
module.exports = {openChatInput};
