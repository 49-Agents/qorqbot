// What the server sends instead of a whole answer when something in it changed (app/qorqut/transport/differences.py).
// `held` is the answer {tag, data} that the reader has, `message` names the answer it starts from (`base`) and the one it leads to
// (`tag`): the whole of it (`full`), or the fields that changed (`set`, `unset`) and in each list with ids the items that changed
// (`lists`). `keys`: list -> the field that is the id of its items. Gives the new answer; null when the message does not fit what is
// held, and the reader then reads the whole answer. What is held stays as it is.
function applyDifference(held, message, keys = {}) {
  if (message.full) return {tag: message.tag, data: message.full};
  if (!held || held.tag !== message.base) return null;
  const data = {...held.data, ...message.set};
  for (const name of message.unset || []) delete data[name];
  for (const [name, {items, order}] of Object.entries(message.lists || {})) {
    const key = keys[name], before = held.data[name];
    if (!key || !Array.isArray(before)) return null;
    const byId = new Map([...before, ...items].map(item => [item[key], item]));
    data[name] = (order || before.map(item => item[key])).map(id => byId.get(id));
    if (data[name].includes(undefined)) return null;
  }
  return {tag: message.tag, data};
}
