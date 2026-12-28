// A draft owns its editor, so chips, selection and upload results stay in one room.
window.ChatComposer = class ChatComposer {
  constructor(editor, room, submit) {
    this.editor = editor;
    this.room = room;
    this.limit = ChatConfig.room.channelKind === 'lobby' ? 2 : 4;
    this.maxText = ChatConfig.room.maxLength;
    this.busy = false;
    this.error = '';
    editor.addEventListener('keydown', event => {
      if (event.isComposing || event.keyCode === 229 || event.target !== editor) return;
      if (event.key === 'Enter') {
        event.preventDefault();
        if (event.shiftKey || event.ctrlKey) this.insertText('\n');
        else submit();
      }
    });
    editor.addEventListener('beforeinput', event => {
      if (event.inputType.startsWith('format') || event.inputType === 'insertFromDrop') {
        event.preventDefault();
      }
      if (event.inputType === 'insertParagraph' || event.inputType === 'insertLineBreak') {
        event.preventDefault();
        this.insertText('\n');
      }
    });
    editor.addEventListener('paste', event => {
      event.preventDefault();
      const data = event.clipboardData;
      if (data.files.length) this.attach([...data.files]);
      else this.insertText(data.getData('text/plain'));
    });
    editor.addEventListener('drop', event => event.preventDefault());
    editor.addEventListener('dragstart', event => event.preventDefault());
    editor.addEventListener('input', () => {
      if (!editor.textContent && editor.childNodes.length === 1 && editor.firstChild.nodeName === 'BR') {
        editor.replaceChildren();
      }
      this.setError('');
      this.numberChips();
    });
    editor.addEventListener('click', event => {
      const chip = event.target.closest('.chat-chip');
      if (!chip || !chip.file || this.busy) return;
      if (event.target.closest('.chat-remove-image')) {
        chip.remove();
        this.numberChips();
        this.setError('');
        editor.focus();
      } else if (event.target.closest('.chat-open-image')) {
        const dialog = document.getElementById('chat-image-preview');
        const image = dialog.querySelector('img');
        const url = URL.createObjectURL(chip.file);
        image.src = url;
        dialog.onclose = () => {
          image.removeAttribute('src');
          URL.revokeObjectURL(url);
        };
        dialog.showModal();
      }
    });
  }

  setError(message) {
    this.error = message;
    if (this.editor.isConnected) document.getElementById('chat-send-error').textContent = message;
  }

  rememberCursor() {
    const selection = window.getSelection();
    if (selection.rangeCount && this.editor.contains(selection.anchorNode) &&
        this.editor.contains(selection.focusNode)) {
      this.cursor = selection.getRangeAt(0).cloneRange();
    }
  }

  focusCursor() {
    const editor = this.editor;
    editor.focus();
    const selection = window.getSelection();
    if (!this.cursor || !editor.contains(this.cursor.commonAncestorContainer)) {
      this.cursor = document.createRange();
      this.cursor.selectNodeContents(editor);
      this.cursor.collapse(false);
    }
    selection.removeAllRanges();
    selection.addRange(this.cursor);
    return this.cursor;
  }

  insertText(text) {
    if (!text || !this.editor.isContentEditable || this.busy) return;
    this.rememberCursor();
    this.focusCursor();
    // Native text insertion keeps undo and never interprets pasted HTML.
    document.execCommand('insertText', false, text);
    this.rememberCursor();
  }

  chips() {
    return [...this.editor.querySelectorAll('.chat-chip')];
  }

  numberChips() {
    this.chips().forEach((chip, i) => {
      chip.querySelector('.chat-open-image span').textContent = ChatConfig.i18n.image + ' ' + (i + 1);
    });
  }

  attach(files) {
    if (!files.length || !this.editor.isContentEditable || this.busy) return;
    const labels = ChatConfig.i18n;
    if (this.chips().length + files.length > this.limit) {
      return this.setError(labels.imageLimit[this.limit]);
    }
    if (files.some(f => !['image/jpeg', 'image/png', 'image/webp'].includes(f.type) ||
                       !f.size || f.size > 5 * 1024 * 1024)) {
      return this.setError(labels.imageType);
    }
    this.rememberCursor();
    const range = this.focusCursor();
    range.deleteContents();
    for (const file of files) {
      const chip = document.getElementById('chat-chip-template').content.firstElementChild.cloneNode(true);
      chip.file = file;
      range.insertNode(chip);
      range.setStartAfter(chip);
      range.collapse(true);
    }
    this.numberChips();
    this.setError('');
    this.editor.scrollTop = this.editor.scrollHeight;
  }

  // Browsers may represent line breaks with either a BR or a block wrapper.
  body(withImages = false) {
    let text = '';
    function read(node) {
      if (node.nodeType === Node.TEXT_NODE) {
        text += node.data;
      } else if (node.file) {
        if (withImages) text += '![](' + node.uploaded + ')';
      } else if (node.nodeName === 'BR') {
        if (node.nextSibling) text += '\n';
      } else {
        if (node.previousSibling && /^(DIV|P)$/.test(node.nodeName)) text += '\n';
        node.childNodes.forEach(read);
      }
    }
    this.editor.childNodes.forEach(read);
    return text.trim();
  }

  async upload(chips) {
    // At most two requests in flight. Wait for both outcomes before enabling retry.
    const pending = chips.filter(chip => !chip.uploaded);
    while (pending.length) {
      const results = await Promise.allSettled(pending.splice(0, 2).map(async chip => {
        const data = new FormData();
        data.append('room', this.room);
        data.append('image', chip.file);
        chip.classList.add('uploading');
        chip.classList.remove('failed');
        try {
          const response = await $.ajax({
            url: ChatConfig.urls.uploadImage, type: 'POST', data,
            processData: false, contentType: false, dataType: 'json', timeout: 90000
          });
          if (!response.url) throw new Error();
          chip.uploaded = response.url;
        } catch (error) {
          chip.classList.add('failed');
          throw error;
        } finally {
          chip.classList.remove('uploading');
        }
      }));
      const failure = results.find(result => result.status === 'rejected');
      if (failure) throw failure.reason;
    }
    return this.body(true);
  }
};
