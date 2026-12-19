// Dependency-free checks for the standalone interaction prototype.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

class Element {
  constructor() {
    this.children = [];
    this.value = '';
    this.clientWidth = 1200;
    this.properties = {};
    this.style = { setProperty: (key, value) => { this.properties[key] = value; } };
    this.pointerId = null;
    this.scrollHeight = this.scrollTop = this.clientHeight = 0;
    const classes = new Set();
    this.classList = {
      add: name => classes.add(name),
      remove: name => classes.delete(name),
      contains: name => classes.has(name),
      toggle(name, force) {
        const enabled = force === undefined ? !classes.has(name) : force;
        if (enabled) classes.add(name); else classes.delete(name);
      },
    };
  }
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  remove() {}
  replaceChildren(...children) { this.children = children; }
  setAttribute() {}
  getBoundingClientRect() { return { left: 0, top: 500, right: 30, bottom: 530 }; }
  showPopover() { this.open = true; }
  hidePopover() { this.open = false; }
  setPointerCapture(id) { this.pointerId = id; }
  hasPointerCapture(id) { return this.pointerId === id; }
  releasePointerCapture() { this.pointerId = null; }
  scrollIntoView() {}
  focus() { document.activeElement = this; }
  setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; }
  querySelector(selector) {
    for (const child of this.children) {
      if (selector.startsWith('.') ? (child.className || '').split(' ').includes(selector.slice(1)) : child.tagName === selector.toUpperCase()) return child;
      const found = child.querySelector?.(selector);
      if (found) return found;
    }
    return null;
  }
  showModal() { this.open = true; }
  close() { this.open = false; this.onclose?.(); }
}
const nodes = new Map();
const timers = new Map();
let nextTimer = 0;
const document = {
  getElementById(id) {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  },
  createElement: tag => { const e = new Element(); e.tagName = tag.toUpperCase(); return e; },
  body: new Element(),
};
const confirmations = [];
const context = vm.createContext({
  document, console, Blob, File, URL,
  confirm: () => confirmations.length ? confirmations.shift() : true,
  prompt: () => null,
  getComputedStyle: () => ({ paddingLeft: '94px', paddingRight: '22px' }),
  window: { innerWidth: 1440, innerHeight: 1000, addEventListener() {} },
  setTimeout(fn) { timers.set(++nextTimer, fn); return nextTimer; },
  clearTimeout(id) { timers.delete(id); },
  location: { reload() {} },
});
const html = fs.readFileSync(`${__dirname}/comic-studio.html`, 'utf8');
assert.equal((html.match(/id="session-select"/g) || []).length, 1);
assert.ok(html.includes('class="session-title-select"'));
assert.ok(!html.includes('<div class="session-switch">'));
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
vm.runInContext(script, context);
const run = source => vm.runInContext(source, context);
function tick() {
  const [id, fn] = timers.entries().next().value;
  timers.delete(id);
  fn();
}
(async () => {
const cancelledDialog = run("askConfirmation({title:'删除确认',description:'影响范围'})");
assert.equal(nodes.get('confirm-dialog').open, true);
nodes.get('confirm-cancel').onclick();
assert.equal(await cancelledDialog, false);
const acceptedDialog = run("askConfirmation({title:'删除确认',description:'影响范围'})");
nodes.get('confirm-form').onsubmit({preventDefault(){}});
assert.equal(await acceptedDialog, true);
run('askConfirmation=async()=>confirm()');
assert.equal(run('state.artifacts.length'), 0);
run("send('完成这集')");
assert.equal(run('state.running'), true);
assert.equal(nodes.get('send').textContent, '停止');
assert.equal(nodes.get('send').disabled, false);
tick();
assert.equal(run('state.activeId'), 'script');
tick();
tick();
assert.equal(run('state.artifacts.length'), 3);
assert.equal(run('state.running'), false);
assert.equal(nodes.get('send').textContent, '发送');
assert.equal(run('state.activeId'), 'script', 'new artifacts must not steal preview');
assert.equal(run('state.unseen'), 2);

run("openArtifact('board'); referenceArtifact(currentArtifact(),currentRevision(currentArtifact()),currentRevision(currentArtifact()).content[1]);send('修改这个镜头');");
assert.equal(run("state.artifacts.find(a=>a.id==='board').revisions.length"), 2);
assert.equal(run('state.viewRevision'), 1, 'view remains on the version the user opened');
assert.equal(run("state.artifacts.find(a=>a.id==='board').revisions[0].content[1].text"), '门内传来与林夏一模一样的声音。');
assert.equal(run("state.artifacts.find(a=>a.id==='board').revisions[1].content[0].text"), '冷白灯闪烁，林夏停在 407 病房门前。');
assert.match(run("state.artifacts.find(a=>a.id==='board').revisions[1].content[1].text"), /逐渐熄灭/);
run("openArtifact('board',1);referenceArtifact(currentArtifact(),currentRevision(currentArtifact()));");
assert.equal(run('state.reference.version'), 1);
assert.equal(run("state.artifacts.find(a=>a.id==='board').path"), '分镜/第二集_镜头设计.json');
assert.equal(run('state.reference.path'), '分镜/第二集_镜头设计.json');
assert.equal(run("buildFileTree(state.artifacts,state.directories).children.get('素材').children.get('场景').children.get('407_走廊氛围.svg').kind"), 'file');
run("state.expandedDirs.delete('素材');renderFileTree()");
assert.equal(run("state.expandedDirs.has('素材')"), false);
run("state.query='素材/场景';renderFileTree()");
assert.equal(nodes.get('artifact-list').children[0].children.length, 1, 'search reveals matching ancestor only');
assert.equal(run("state.expandedDirs.has('素材')"), false, 'search must preserve collapsed state');
run("state.query='不存在';render()");
assert.equal(nodes.get('artifact-list').children[0].textContent, '没有找到匹配的文件');
run("state.query='';state.directories.push('空目录');renderFileTree()");
assert.equal(run("buildFileTree(state.artifacts,state.directories).children.get('空目录').children.size"), 0);
assert.throws(() => run("validateWorkspacePath('../outside')"), /Invalid workspace/);
assert.throws(() => run("validateWorkspacePath('/absolute')"), /Invalid workspace/);

run("closeArtifact('board')");
assert.equal(run('state.artifacts.length'), 3, 'closing a preview must retain artifacts');
run("startDemo()");
assert.equal(timers.size, 1);
run("$('send').onclick()");
assert.equal(timers.size, 0);
assert.equal(run('state.artifacts.length'), 3);
run("openArtifact('board',1);startDemo();");
const openTabs = run('state.openIds.join()');
run("$('close-workspace').onclick()");
assert.equal(run('state.workspaceOpen'), false);
assert.equal(run('state.running'), true, 'collapsing must not stop the agent');
assert.equal(nodes.get('artifact-workspace').hidden, true);
assert.equal(nodes.get('expand-workspace').hidden, false);
tick();
assert.equal(run('state.workspaceOpen'), false, 'new output must not reopen the panel');
assert.equal(run('state.openIds.join()'), openTabs);
assert.equal(run('state.activeId'), 'board');
assert.equal(run('state.viewRevision'), 1);
run("$('expand-workspace').onclick()");
assert.equal(nodes.get('artifact-workspace').hidden, false);
assert.equal(run('state.viewRevision'), 1, 'reopening must retain the chosen revision');
run("$('close-workspace').onclick();openArtifact('mood')");
assert.equal(run('state.workspaceOpen'), true, 'opening a message artifact expands workspace');
run("$('send').onclick()");
run("setWorkspaceOpen(true);divider.onpointerdown({button:0,pointerId:7,preventDefault(){}});divider.onpointermove({pointerId:7,clientX:644});");
assert.equal(nodes.get('studio-layout').properties['--chat-width'], '550px');
assert.equal(run('state.running'), false, 'resizing must not start generation');
run("divider.onpointermove({pointerId:8,clientX:999})");
assert.equal(nodes.get('studio-layout').properties['--chat-width'], '550px', 'ignore other pointers');
run("divider.onpointermove({pointerId:7,clientX:0})");
assert.equal(nodes.get('studio-layout').properties['--chat-width'], '300px');
run("divider.onpointermove({pointerId:7,clientX:9999});divider.onpointercancel({pointerId:7});");
assert.equal(nodes.get('studio-layout').properties['--chat-width'], '746px');
assert.equal(run("document.body.classList.contains('resizing-panels')"), false);
run("divider.onkeydown({key:'ArrowLeft',preventDefault(){}})");
assert.equal(nodes.get('studio-layout').properties['--chat-width'], '726px');
const savedRatio = run('state.splitRatio');
run("setWorkspaceOpen(false);setWorkspaceOpen(true)");
assert.equal(run('state.splitRatio'), savedRatio);
assert.equal(nodes.get('studio-layout').properties['--chat-width'], '726px');
nodes.get('studio-layout').clientWidth = 1000;
run('updateSplit()');
assert.equal(nodes.get('studio-layout').properties['--chat-width'], '546px', 'resize clamps to minimum work width');
run('divider.ondblclick()');
assert.equal(run('state.splitRatio'), 0.32);
const originalSession = run('state.id');
run("$('input').value='保留草稿';startDemo()");
tick();
const originalMessageCount = run('state.messageBox.children.length');
run("$('new-session').onclick()");
const secondSession = run('state.id');
assert.notEqual(secondSession, originalSession);
assert.equal(run('state.artifacts.length'), 0, 'new session has isolated files');
assert.equal(run('state.running'), false);
assert.equal(nodes.get('input').value, '');
assert.equal(nodes.get('send').textContent, '发送');
assert.equal(nodes.get('send').disabled, true);
assert.equal(run("sessions[0].running"), true, 'new session does not stop old execution');
run("send('新会话任务')");
tick(); // Old session creates its second file in the background.
assert.equal(run('state.artifacts.length'), 0, 'background result cannot leak into current session');
tick(); // New session creates its first file.
assert.equal(run('state.artifacts.length'), 1);
const delayedCallback = timers.get(run('state.timer'));
run("$('send').onclick()");
assert.equal(run('state.stopped'), true);
assert.equal(nodes.get('send').textContent, '发送');
assert.equal(run('state.artifacts.length'), 1, 'stopping preserves completed files');
delayedCallback();
assert.equal(run('state.artifacts.length'), 1, 'late callbacks cannot resume a stopped execution');
tick(); // Old session finishes normally.
assert.equal(run("sessions[0].running"), false);
run(`switchSession('${originalSession}')`);
assert.equal(nodes.get('input').value, '保留草稿');
assert.equal(run('state.artifacts.length'), 3);
assert.ok(run('state.messageBox.children.length') > originalMessageCount);
run(`switchSession('${secondSession}')`);
assert.equal(run('state.artifacts.length'), 1);
assert.equal(run('state.stopped'), true);
run('newSession();createFolder("资料");');
assert.equal(run('state.selectedFolder'), '资料');
assert.throws(() => run('createFolder("../逃逸")'), /文件夹名称/);
await run('uploadFiles([new File(["原始内容"],"剧本.txt",{type:"text/plain"}),new File(["binary"],"参考.png",{type:"image/png"})])');
assert.equal(run('state.artifacts.length'), 2);
assert.equal(run('state.artifacts[0].path'), '资料/剧本.txt');
assert.equal(run('state.artifacts[1].type'), 'image');
run('openArtifact(state.artifacts[0].id);beginEdit(currentArtifact());state.edits.get(state.activeId).text="编辑后内容";');
assert.equal(run('saveEdit(state.activeId)'), true);
assert.equal(run('currentArtifact().revisions.at(-1).content'), '编辑后内容');
run('beginEdit(currentArtifact());state.edits.get(state.activeId).text="未保存";currentArtifact().revisions.push({version:3,type:"text",content:"外部更新"});');
assert.equal(run('saveEdit(state.activeId)'), false, 'concurrent edits must not overwrite');
confirmations.push(false);
assert.equal(await run('deletePath("资料",true)'), false);
assert.equal(run('state.artifacts.length'), 2);
assert.equal(run('state.edits.size'), 1);
run('referenceArtifact(currentArtifact(),currentRevision(currentArtifact()))');
assert.equal(await run('deletePath("资料",true)'), true);
assert.equal(run('state.artifacts.length'), 0);
assert.equal(run('state.openIds.length'), 0);
assert.equal(run('state.edits.size'), 0);
assert.equal(run('state.reference'), null);
assert.equal(run('state.selectedFolder'), '');
run('createFolder("新目录")');
assert.throws(() => run('state.selectedFolder="";createFolder("新目录")'), /已存在/);
await run('uploadFiles([new File(["内容"],"说明.txt",{type:"text/plain"})])');
confirmations.push(false);
await run('uploadFiles([new File(["不覆盖"],"说明.txt",{type:"text/plain"})])');
assert.equal(run('state.artifacts[0].revisions.length'), 1);
await run('uploadFiles([new File(["确认覆盖"],"说明.txt",{type:"text/plain"})])');
assert.equal(run('state.artifacts[0].revisions.length'), 2);
const uploadOwner = run('state.id');
const uploading = run('uploadFiles([{name:"异步.txt",type:"text/plain",size:6,text:async()=>"上传内容"}])');
run('newSession()');
await uploading;
assert.equal(run('state.artifacts.length'), 0, 'upload must finish in its original session');
assert.equal(run(`sessions.find(s=>s.id==='${uploadOwner}').artifacts.length`), 2);
run('showNewFolder()');
assert.equal(nodes.get('folder-form').hidden, false);
nodes.get('folder-name').value = '../错误';
nodes.get('folder-form').onsubmit({preventDefault(){}});
assert.equal(nodes.get('folder-form').hidden, false);
assert.match(nodes.get('folder-error').textContent, /名称/);
nodes.get('folder-name').value = '新资料';
nodes.get('folder-form').onsubmit({preventDefault(){}});
assert.equal(nodes.get('folder-form').hidden, true);
assert.equal(run('state.selectedFolder'), '新资料');
await run('uploadFiles([{name:"损坏.txt",type:"text/plain",size:1,text:async()=>{throw new Error("读取失败")}}])');
assert.equal(run('state.uploads.at(-1).status'), '失败');
assert.match(run('state.uploads.at(-1).error'), /读取失败/);
await run('uploadFiles([new File(["原文"],"验证.txt",{type:"text/plain"})])');
run('askConfirmation=()=>new Promise(resolve=>globalThis.confirmResolver=resolve)');
const changedWhileConfirming = run('deletePath("新资料",true)');
run('state.artifacts[0].revisions.push({version:2,type:"text",content:"Agent 更新"});confirmResolver(true)');
assert.equal(await changedWhileConfirming, false, 'recheck deletion scope after asynchronous confirmation');
assert.equal(run('state.artifacts.length'), 1);
run('askConfirmation=async()=>confirm();newSession()');
await run('uploadFiles([new File(["编辑内容"],"编辑.txt",{type:"text/plain"})])');
run('send("根据上传资料创作")');
assert.equal(run('state.running'), true, 'uploaded files must not block starting an agent task');
run('stopSession();openArtifact(state.artifacts[0].id);beginEdit(currentArtifact())');
const editor = nodes.get('preview').querySelector('.file-editor');
editor.value = '正在编辑的内容';
editor.oninput();
editor.focus();
editor.setSelectionRange(3, 5);
editor.scrollTop = 25;
nodes.get('preview').scrollTop = 37;
run('publishArtifact({id:"background-file",path:"其他/资料.txt",type:"text",content:"后台新增"})');
const restoredEditor = nodes.get('preview').querySelector('.file-editor');
assert.equal(restoredEditor.value, '正在编辑的内容');
assert.equal(restoredEditor.selectionStart, 3);
assert.equal(restoredEditor.selectionEnd, 5);
assert.equal(restoredEditor.scrollTop, 25);
assert.equal(nodes.get('preview').scrollTop, 37);
assert.equal(run('state.unseen'), 1);
run("$('view-updates').onclick()");
assert.equal(run('state.activeId'), 'background-file');
assert.equal(run('state.unseen'), 0);
const messages = nodes.get('messages');
messages.scrollHeight = 2000;messages.clientHeight = 300;messages.scrollTop = 0;
run('message("assistant","新增消息")');
assert.equal(run('state.unread'), 1);
assert.equal(messages.scrollTop, 0, 'new messages do not steal scroll position');
assert.equal(nodes.get('latest-row').hidden, false);
run("$('jump-latest').onclick()");
assert.equal(run('state.unread'), 0);
assert.equal(messages.scrollTop, 2000);
assert.equal(run('hasWorkspaceChanges()'), true);
run('newSession()');
const modelSession = run('state.id');
assert.equal(run('selectModel("text2image","gpt-image-demo")'), true);
assert.equal(run('selectModel("image2video","veo-demo")'), true);
assert.equal(run('selectModel("llm","gpt-demo")'), true);
assert.equal(run('selectModel("llm","veo-demo")'), false, 'reject cross-category model selection');
run('send("用这些模型创作")');
assert.equal(run('state.lastRequestModels.llm'), 'gpt-demo');
assert.equal(run('state.runModels.text2image'), 'gpt-image-demo');
run('selectModel("llm","deepseek-demo")');
assert.equal(run('state.runModels.llm'), 'gpt-demo', 'model selection must not change a running task');
assert.equal(nodes.get('model-note').hidden, false);
run('stopSession();newSession()');
assert.equal(run('state.models.llm'), 'default');
run(`switchSession('${modelSession}')`);
assert.equal(nodes.get('model-llm').value, 'deepseek-demo');
assert.equal(nodes.get('model-text2image').value, 'gpt-image-demo');
assert.equal(nodes.get('model-image2video').value, 'veo-demo');
assert.equal(nodes.get('model-note').hidden, true);
context.sampleMarkdown = '# 故事标题\n\n<script>alert(1)</script>';
run('openModelPicker("llm")');
assert.equal(nodes.get('model-menu').open, true);
const modelChoice = nodes.get('model-menu').children.find(node => node.textContent.startsWith('GPT'));
modelChoice.onclick();
assert.equal(run('state.models.llm'), 'gpt-demo');
assert.equal(nodes.get('model-menu').open, false);
assert.ok(!html.includes('<span>文生图</span>'));
assert.ok(!html.includes('<span>图生视频</span>'));
assert.ok(!html.includes('<span>大语言模型</span>'));
const readingPage = run('renderDocument({name:"故事.md"},{content:sampleMarkdown})');
assert.equal(readingPage.children[0].tagName, 'H2');
assert.equal(readingPage.children[0].textContent, '故事标题');
assert.equal(readingPage.children[1].textContent, '<script>alert(1)</script>', 'text content must not execute as HTML');
console.log('PASS: session models, safe document preview and existing workspace interactions');
})().catch(error => { console.error(error); process.exitCode = 1; });
