$(function() {
  'use strict';

  var csrfToken = $('#csrf-token').val();
  var toggleDarkmodeUrl = $('#toggle-darkmode-url').val();

  // Dark mode toggle
  $('.mode-option').on('click', function() {
    var mode = $(this).data('mode');

    // Skip if already on this mode
    if ($(this).hasClass('active')) {
      return;
    }

    // Toggle visually immediately for better UX
    $('.mode-option').removeClass('active');
    $(this).addClass('active');

    // Send AJAX request to set dark mode
    $.ajax({
      url: toggleDarkmodeUrl,
      type: 'POST',
      data: {
        csrfmiddlewaretoken: csrfToken,
        mode: mode
      },
      success: function() {
        // Reload to apply dark mode CSS
        location.reload();
      },
      error: function() {
        alert('Failed to toggle dark mode. Please try again.');
        location.reload();
      }
    });
  });

  var gallery = document.querySelector('.background-gallery');
  var picker = gallery.querySelector('.bg-file');

  // Keep the current scroll position and any in-progress edits when toggling.
  window.addEventListener('dynamic-effect-change', function(event) {
    const { christmas_mode, christmas_path } = event.detail;
    document.getElementById('christmas-notice').hidden = !christmas_mode;
    const cards = Array.from(gallery.querySelectorAll('.bg-card[data-id]'));
    const selected = christmas_mode
      ? cards.find(card => card.dataset.samplePath === christmas_path)
      : cards.find(card => card.hasAttribute('data-saved'));
    const current = selected || gallery.querySelector('.bg-none');
    gallery.querySelectorAll('.bg-select, .bg-none').forEach(function(button) {
      const card = button.closest('.bg-card');
      card.classList.toggle('selected', card === current);
      button.setAttribute('aria-pressed', String(card === current));
      button.querySelector('.bg-check').hidden = card !== current;
    });
    document.querySelectorAll('.effect-form').forEach(function(form) {
      form.querySelector('button').classList.toggle('selected', form.dynamic_effect.value === window.DYNAMIC_EFFECT);
    });
  });

  function update(action, card, file, name, confirmedCount) {
    if (gallery.inert) return;
    var data = new FormData();
    data.append('csrfmiddlewaretoken', csrfToken);
    data.append('action', action);
    if (card) data.append('id', card.dataset.id);
    if (confirmedCount !== undefined) data.append('confirmed_count', confirmedCount);
    if (file) data.append('image', file);
    if (name) data.append('name', name);

    gallery.inert = true;
    gallery.setAttribute('aria-busy', 'true');
    $.ajax({
      url: gallery.dataset.url,
      type: 'POST',
      dataType: 'json',
      data: data,
      processData: false,
      contentType: false
    }).done(function(result) {
      if (result.confirmation) {
        gallery.inert = false;
        gallery.removeAttribute('aria-busy');
        if (confirm(result.confirmation)) update('delete', card, null, null, result.count);
        return;
      }
      location.reload();
    }).fail(function(xhr) {
      gallery.inert = false;
      gallery.removeAttribute('aria-busy');
      alert((xhr.responseJSON && xhr.responseJSON.error) || gallery.dataset.error);
    });
  }

  $(gallery).on('click', '.bg-upload', function() {
    picker.value = '';
    picker.dataset.action = this.dataset.action;
    picker.accept = 'image/jpeg,image/png,image/webp' + (this.dataset.action === 'upload_sample' ? ',image/gif' : '');
    picker.click();
  }).on('change', '.bg-file', function() {
    if (this.files.length) update(this.dataset.action, null, this.files[0]);
  }).on('click', '.bg-select, .bg-apply', function() {
    update('select', this.closest('.bg-card'));
  }).on('click', '.bg-none', function() {
    update('clear');
  }).on('click', '.bg-delete', function() {
    var card = this.closest('.bg-card');
    if (this.hasAttribute('data-sample')) update('preview_delete', card);
    else if (confirm(gallery.dataset.confirm)) update('delete', card);
  }).on('click', '.bg-rename', function() {
    var input = this.nextElementSibling;
    input.value = this.querySelector('span').textContent;
    this.hidden = true;
    input.hidden = false;
    input.focus();
    input.select();
  }).on('keydown', '.bg-editor', function(event) {
    if (event.originalEvent.isComposing) return;
    if (event.key === 'Escape') this.value = '';
    if (event.key === 'Enter' || event.key === 'Escape') {
      event.preventDefault();
      this.blur();
      this.previousElementSibling.focus();
    }
  }).on('focusout', '.bg-editor', function() {
    var caption = this.previousElementSibling;
    var name = this.value.trim();
    this.hidden = true;
    caption.hidden = false;
    if (name && name !== caption.querySelector('span').textContent) {
      update('rename', this.closest('.bg-card'), null, name);
    }
  });
});
