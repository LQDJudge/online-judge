/* Confirm changed Save without changing a pending request merely by opening an editor. */
(function () {
  "use strict";
  if (window.jQuery) {
    window.jQuery.ajaxPrefilter(function (options, originalOptions) {
      var originalError = options.error;
      options.error = function (xhr) {
        var response = xhr.responseJSON;
        if (response && response.requires_publication_confirmation &&
            !(options.headers && options.headers["X-Publication-Confirmation-Token"] === response.publication_confirmation_token)) {
          xhr.reviewSaveConfirming = true;
          var errorContext = this, errorArguments = arguments;
          confirmReviewSave(response).then(function (confirmed) {
            if (confirmed) {
              var retry = window.jQuery.extend({}, originalOptions);
              retry.headers = window.jQuery.extend({}, options.headers, {"X-Confirm-Withdraw-Publication": "1", "X-Publication-Confirmation-Token": response.publication_confirmation_token});
              window.jQuery.ajax(retry);
            } else if (originalError) {
              xhr.reviewSaveCancelled = true;
              originalError.apply(errorContext, errorArguments);
            }
          });
          return;
        }
        if (originalError) originalError.apply(this, arguments);
      };
    });
  }
  // Serialize confirmations from concurrent AJAX saves instead of replacing a dialog's handlers.
  var confirmationQueue = Promise.resolve();
  function confirmReviewSave(result) {
    var decision = confirmationQueue.then(function () {
      return new Promise(function (resolve) {
        var dialog = document.getElementById("review-save-dialog");
        if (!dialog || !dialog.showModal) return resolve(window.confirm(result.error));
        var confirmed = false;
        var heading = dialog.querySelector("[data-save-heading]");
        if (heading) heading.textContent = result.requires_review_confirmation ? heading.dataset.reviewTitle : heading.dataset.publicationTitle;
        dialog.querySelector("[data-save-message]").textContent = result.error;
        dialog.querySelector("[data-save-close]").onclick = function () { dialog.close(); };
        dialog.querySelector("[data-save-confirm]").onclick = function () { confirmed = true; dialog.close(); };
        dialog.onclose = function () { resolve(confirmed); };
        dialog.onclick = function (event) { if (event.target === dialog) dialog.close(); };
        dialog.showModal();
      });
    });
    confirmationQueue = decision.catch(function () {});
    return decision;
  }
  window.confirmReviewSave = confirmReviewSave;
  function values(form) {
    return JSON.stringify(Array.from(new FormData(form).entries()).filter(function (item) {
      return item[0] !== "csrfmiddlewaretoken" && item[0] !== "confirm_withdraw_publication" && item[0] !== "publication_confirmation_token";
    }).map(function (item) {
      var value = item[1];
      return [item[0], value instanceof File ? [value.name, value.size, value.lastModified] : value];
    }));
  }
  function initializePublicationSave() {
    document.querySelectorAll("form[data-pending-publication], form[data-live-contest-warning]").forEach(function (form) {
      var initial = values(form);
      var visibility = form.dataset.publicationVisibilityField && form.querySelector("[name='" + form.dataset.publicationVisibilityField + "']");
      var initiallyVisible = visibility && visibility.checked;
      var probing = false;
      form.addEventListener("submit", function (event) {
        if (visibility && visibility.checked && !initiallyVisible && !form.dataset.publishConfirmed) {
          event.preventDefault();
          event.stopImmediatePropagation();
          var submitter = event.submitter;
          var publishDialog = document.getElementById("publish-confirmation-dialog");
          function confirmPublication() {
            form.dataset.publishConfirmed = "1";
            if (form.requestSubmit) form.requestSubmit(submitter || undefined);
            else form.submit();
          }
          if (!publishDialog || !publishDialog.showModal) {
            if (window.confirm(form.dataset.publishWarning)) confirmPublication();
            return;
          }
          publishDialog.querySelector("[data-publish-close]").onclick = function () { publishDialog.close(); };
          publishDialog.querySelector("[data-publish-confirm]").onclick = function () { publishDialog.close(); confirmPublication(); };
          publishDialog.onclick = function (click) { if (click.target === publishDialog) publishDialog.close(); };
          publishDialog.showModal();
          return;
        }
        if (form.dataset.reviewSaveProbe === "1" && !form.dataset.reviewSaveProbePassed) {
          event.preventDefault();
          event.stopImmediatePropagation();
          if (probing) return;
          probing = true;
          var submitter = event.submitter;
          var csrf = form.querySelector("input[name='csrfmiddlewaretoken']");
          function resume() {
            probing = false;
            form.dataset.reviewSaveProbePassed = "1";
            if (form.requestSubmit) form.requestSubmit(submitter || undefined);
            else form.submit();
          }
          fetch(form.action || window.location.href, {
            method: "POST",
            credentials: "same-origin",
            headers: {"X-Requested-With": "XMLHttpRequest", "X-Review-Save-Probe": "1", "X-Review-Save-Changed": form.dataset.reviewSaveAlwaysChanged === "1" || values(form) !== initial ? "1" : "0", "X-CSRFToken": csrf ? csrf.value : ""}
          }).then(function (response) {
            return response.json();
          }).then(function (result) {
            if (!result.requires_review_confirmation && !result.requires_publication_confirmation) return resume();
            if (form.dataset.liveContestWarning && values(form) !== initial) {
              result.error += "\n\n" + form.dataset.liveContestWarning;
            }
            function confirmSave() {
              var confirmInput = document.createElement("input");
              confirmInput.type = "hidden";
              confirmInput.name = "confirm_withdraw_publication";
              confirmInput.value = "1";
              form.appendChild(confirmInput);
              var tokenInput = document.createElement("input");
              tokenInput.type = "hidden";
              tokenInput.name = "publication_confirmation_token";
              tokenInput.value = result.publication_confirmation_token;
              form.appendChild(tokenInput);
              resume();
            }
            return confirmReviewSave(result).then(function (confirmed) {
              if (confirmed) confirmSave();
              else { probing = false; delete form.dataset.publishConfirmed; }
            });
          }).catch(resume);
          return;
        }
        delete form.dataset.reviewSaveProbePassed;
        if (values(form) === initial || form.querySelector("input[name='confirm_withdraw_publication']")) return;
        var warning = form.dataset.pendingPublication === "1" ? form.dataset.publicationSaveWarning : "";
        if (form.dataset.liveContestWarning) warning += (warning ? "\n\n" : "") + form.dataset.liveContestWarning;
        if (!warning) return;
        if (!window.confirm(warning)) {
          delete form.dataset.publishConfirmed;
          event.preventDefault();
          event.stopImmediatePropagation();
          return;
        }
        var confirmInput = document.createElement("input");
        confirmInput.type = "hidden";
        confirmInput.name = "confirm_withdraw_publication";
        confirmInput.value = "1";
        form.appendChild(confirmInput);
        var tokenInput = document.createElement("input");
        tokenInput.type = "hidden";
        tokenInput.name = "publication_confirmation_token";
        tokenInput.value = form.dataset.publicationConfirmationToken || "";
        form.appendChild(tokenInput);
      }, true);
    });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializePublicationSave);
  } else {
    initializePublicationSave();
  }
}());
