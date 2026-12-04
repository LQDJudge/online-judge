$('#filter-form label[for]').on('click', function (event) {
  var $select = $(this.control).filter('select.select2-hidden-accessible');
  if ($select.length && !$select.prop('disabled')) {
    event.preventDefault();
    $select.select2('open');
  }
});
