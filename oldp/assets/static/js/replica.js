/* Replica layout: the only behaviour the shared account templates need
   without Bootstrap's scripts, i.e. closing a message with its "x" button. */
document.addEventListener('click', function (event) {
    var button = event.target.closest('[data-dismiss="alert"]');
    if (!button) {
        return;
    }
    var alert = button.closest('.alert');
    if (alert) {
        alert.remove();
    }
});
