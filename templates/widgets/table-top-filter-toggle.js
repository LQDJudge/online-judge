var filterToggle = document.getElementById('table-top-filter-toggle');
var extraFilters = document.getElementById('table-top-extra-filters');
function toggleExtraFilters(expanded) {
  extraFilters.hidden = !expanded;
  filterToggle.setAttribute('aria-expanded', String(expanded));
}
toggleExtraFilters(extraFilters.hasAttribute('data-active'));
filterToggle.hidden = false;
filterToggle.addEventListener('click', function () {
  toggleExtraFilters(extraFilters.hidden);
});
