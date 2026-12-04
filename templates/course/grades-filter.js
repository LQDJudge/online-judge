$(function () {
  $('#search-org').select2({allowClear: true, width: '100%'})
    .next('.select2-container').find('.select2-search__field')
    .attr('aria-labelledby', 'grades-group-label');

  function scrollToGradeRow(row) {
    if (row) row.scrollIntoView({behavior: 'smooth', block: 'center'});
  }
  if (new URLSearchParams(window.location.search).get('focus')) {
    scrollToGradeRow(document.querySelector('#users-table tr.highlight'));
  }
  $('#my-rank-btn').on('click', function (event) {
    event.preventDefault();
    var params = new URLSearchParams(window.location.search);
    var mine = document.getElementById('my-grades-row');
    if (Number($(this).data('page')) === Number(params.get('page') || 1) && mine) {
      mine.classList.add('highlight');
      scrollToGradeRow(mine);
      return;
    }
    params.set('focus', $(this).data('username'));
    params.delete('page');
    window.location.search = params.toString();
  });
});
