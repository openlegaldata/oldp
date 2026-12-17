// main JS for Web app
// - facets show
// - clickable reference markers -> scroll to reference section
// - toggle entity markers
// - read more for case text
// - dropdown navbar

(function() {
    // Show hidden facets
    window.showMoreFacets = function(btn) {
      btn.style.display = 'none';
      const facetName = btn.dataset.facetName;
      document
        .querySelectorAll(`.search-facet-more[data-facet-name="${facetName}"]`)
        .forEach(el => {
          // simple fade-in
          el.style.opacity = 0;
          el.style.display = '';
          let last = +new Date();
          const tick = function() {
            el.style.opacity = +el.style.opacity + (new Date() - last) / 200;
            last = +new Date();
  
            if (+el.style.opacity < 1) {
              (window.requestAnimationFrame && requestAnimationFrame(tick)) || setTimeout(tick, 16);
            }
          };
          tick();
        });
    };
  
    // Click on a reference marker
    window.clickRefMarker = function(link) {
      const markerId = link.dataset.markerId;
      const markers = Array.from(document.querySelectorAll(`.ref-marker-id-${markerId}`));
  
      if (markers.length === 1) {
        // redirect to marker location
        const parent = markers[0].parentElement;
        const refLink = parent.querySelector('.reference-link');
        const unassigned = parent.querySelector('.reference-unassigned');
        if (refLink && refLink.href) {
          window.location.href = refLink.href;
        } else if (unassigned) {
          openCitationPopover(unassigned, link);
        }
      } else {
        // smooth-scroll to #references, with the entries visible
        if (markers.length) {
          showReferencesTab(markers[0].closest('[role="tabpanel"]'));
        }
        const refs = document.getElementById('references');
        if (refs) {
          refs.scrollIntoView({ behavior: 'smooth' });
        }
      }
  
      return false;
    };

    // Reference markers render as <a class="ref" data-marker-id="..."> WITHOUT
    // an inline onclick (inline handlers are stripped by the HTML sanitizer).
    // Bind the click behaviour via event delegation so it works for any ref
    // anchor present now or added later.
    document.addEventListener('click', function(e) {
      const link = e.target.closest && e.target.closest('a.ref[data-marker-id]');
      if (link) {
        e.preventDefault();
        window.clickRefMarker(link);
      }
    });

    // URL of a login or signup page that returns to the page `next`
    function withNext(url, next) {
      return url + '?next=' + encodeURIComponent(next);
    }

    // Links to login and signup return to the current page. The page is added
    // on click: a different login URL on each page would multiply the URLs that
    // crawlers find.
    document.addEventListener('click', function(e) {
      const link = e.target.closest && e.target.closest('a[data-login-link]');
      if (!link) return;
      const here = window.location;
      const next = here.pathname.startsWith('/accounts/')
        ? new URLSearchParams(here.search).get('next')
        : here.pathname + here.search + here.hash;
      if (next) link.href = withNext(link.pathname, next);
    });

    // Tabs of the references list
    function showReferencesTab(panel) {
      if (!panel) return;
      closeCitationPopover(false);
      document.querySelectorAll('.references-tabs [role="tab"]').forEach(function(tab) {
        const selected = tab.getAttribute('aria-controls') === panel.id;
        tab.classList.toggle('active', selected);
        tab.setAttribute('aria-selected', selected ? 'true' : 'false');
        tab.tabIndex = selected ? 0 : -1;
        document.getElementById(tab.getAttribute('aria-controls')).hidden = !selected;
      });
    }

    document.addEventListener('click', function(e) {
      const tab = e.target.closest && e.target.closest('.references-tabs [role="tab"]');
      if (tab) showReferencesTab(document.getElementById(tab.getAttribute('aria-controls')));
    });
    document.addEventListener('keydown', function(e) {
      const tab = e.target.closest && e.target.closest('.references-tabs [role="tab"]');
      if (!tab || (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight')) return;
      e.preventDefault();
      // There are two tabs, so both arrow keys lead to the other one
      const other = Array.from(document.querySelectorAll('.references-tabs [role="tab"]'))
        .find(function(el) { return el !== tab; });
      showReferencesTab(document.getElementById(other.getAttribute('aria-controls')));
      other.focus();
    });

    // Popover for citations without a target. They have no link on purpose:
    // all URLs are built here, on click, so that crawlers do not follow them.
    let citationPopover = null;

    function closeCitationPopover(restoreFocus) {
      if (!citationPopover) return;
      citationPopover.element.remove();
      citationPopover.button.setAttribute('aria-expanded', 'false');
      if (restoreFocus) citationPopover.anchor.focus();
      citationPopover = null;
    }

    // button: the entry in the references list, anchor: what was clicked
    function openCitationPopover(button, anchor) {
      const template = document.getElementById('citation-popover-template');
      if (!template) return;
      const wasOpenHere = citationPopover && citationPopover.anchor === anchor;
      closeCitationPopover(false);
      if (wasOpenHere) return;

      const element = template.content.firstElementChild.cloneNode(true);
      const citation = button.textContent.trim().replace(/\s+/g, ' ');
      const kind = button.dataset.citationKind;
      const baseUrl = '/references/' + button.dataset.referenceId + '/';
      element.querySelector('.citation-popover-title').textContent = citation;
      element.querySelectorAll('[data-kind]').forEach(function(el) {
        el.hidden = el.dataset.kind !== kind;
      });

      element.addEventListener('click', function(e) {
        const target = e.target.closest('[data-action]');
        if (!target) return;
        // Quoted, or the search also finds texts with the same numbers elsewhere
        const query = encodeURIComponent('"' + citation.replace(/"/g, '') + '"');
        switch (target.dataset.action) {
          case 'close': closeCitationPopover(true); break;
          // The login page sends users who are signed in straight on
          case 'search': window.location.href = withNext(target.dataset.loginUrl, target.dataset.url + '?q=' + query); break;
          case 'suggest': window.location.href = baseUrl + 'suggest/'; break;
        }
      });

      document.body.appendChild(element);
      citationPopover = { element: element, button: button, anchor: anchor };
      button.setAttribute('aria-expanded', 'true');
      positionCitationPopover();
      element.scrollIntoView({ block: 'nearest' });
      element.focus({ preventScroll: true });

      fetch(baseUrl + 'info/')
        .then(function(r) { return r.ok ? r.json() : Promise.reject(r.status); })
        .then(function(info) {
          const citing = element.querySelector('.citation-popover-citing');
          citing.textContent = info.citing;
          citing.hidden = !info.citing;
          const list = element.querySelector('.citation-popover-matches ul');
          info.matches.forEach(function(match) {
            const link = document.createElement('a');
            link.href = match.url;
            link.textContent = match.title;
            const li = document.createElement('li');
            li.appendChild(link);
            list.appendChild(li);
          });
          element.querySelector('.citation-popover-matches').hidden = !info.matches.length;
          element.querySelector('[data-action="suggest"]').hidden = !info.can_suggest;
          if (citationPopover && citationPopover.element === element) {
            positionCitationPopover();
            element.scrollIntoView({ block: 'nearest' });
          }
        })
        .catch(function() { /* the search works without the details */ });
    }

    function positionCitationPopover() {
      if (!citationPopover) return;
      const element = citationPopover.element;
      const rect = citationPopover.anchor.getClientRects()[0];
      if (!rect) return;
      const margin = 8;
      const maxLeft = document.documentElement.clientWidth - element.offsetWidth - margin;
      const below = rect.bottom + element.offsetHeight + margin <= window.innerHeight;
      // The page header stays at the top on larger screens
      const header = document.querySelector('.bd-navbar');
      const visibleTop = header ? Math.max(0, header.getBoundingClientRect().bottom) : 0;
      const fitsAbove = rect.top - element.offsetHeight - margin >= visibleTop;
      const top = below || !fitsAbove ? rect.bottom + margin : rect.top - element.offsetHeight - margin;
      element.style.left = window.scrollX + Math.max(margin, Math.min(rect.left, maxLeft)) + 'px';
      element.style.top = window.scrollY + top + 'px';
    }

    document.addEventListener('click', function(e) {
      const button = e.target.closest && e.target.closest('.reference-unassigned');
      if (button) {
        openCitationPopover(button, button);
      } else if (citationPopover && !e.target.closest('.citation-popover, a.ref')) {
        closeCitationPopover(false);
      }
    });
    document.addEventListener('keydown', function(e) {
      if (e.key === 'Escape') closeCitationPopover(true);
    });
    window.addEventListener('resize', positionCitationPopover);

    // Show in the text which citations have no target
    document.addEventListener('DOMContentLoaded', function() {
      document.querySelectorAll('a.ref[data-marker-id]').forEach(function(link) {
        const entries = document.querySelectorAll('.ref-marker-id-' + link.dataset.markerId);
        if (entries.length === 1 && entries[0].parentElement.querySelector('.reference-unassigned')) {
          link.classList.add('ref-unassigned');
          link.setAttribute('role', 'button');
        }
      });
    });

    // Toggle entity markers on/off
    window.toggleEntityMarkers = function(type) {
      document
        .querySelectorAll(`span.entity-${type}`)
        .forEach(el => el.classList.toggle('entity-off'));
      document
        .querySelectorAll(`button.entity-${type} i`)
        .forEach(icon => icon.classList.toggle('fa-toggle-on'));
    };
  
    // Toggle individual markers on/off
    window.toggleMarkers = function(labelId) {
      document
        .querySelectorAll(`span.marker-label${labelId}`)
        .forEach(el => el.classList.toggle('marker-off'));
      document
        .querySelectorAll(`button.marker-label${labelId} i`)
        .forEach(icon => {
          icon.classList.toggle('fa-toggle-off');
          icon.classList.toggle('fa-toggle-on');
        });
    };
  
    // Autocomplete widgets
    document.addEventListener('DOMContentLoaded', function() {
      document.querySelectorAll('.autocomplete-widget').forEach(function(container) {
        var url = container.dataset.autocompleteUrl;
        var textInput = container.querySelector('input[type="text"]');
        var hiddenInput = container.querySelector('input[type="hidden"]');
        var dropdown = container.querySelector('.autocomplete-dropdown');
        var debounceTimer = null;
        var activeIndex = -1;

        textInput.addEventListener('input', function() {
          hiddenInput.value = '';
          activeIndex = -1;
          var query = textInput.value.trim();
          clearTimeout(debounceTimer);
          if (query.length < 1) {
            dropdown.innerHTML = '';
            dropdown.style.display = 'none';
            return;
          }
          debounceTimer = setTimeout(function() {
            fetch(url + '?q=' + encodeURIComponent(query))
              .then(function(r) { return r.json(); })
              .then(function(data) {
                dropdown.innerHTML = '';
                activeIndex = -1;
                if (!data.results || data.results.length === 0) {
                  dropdown.style.display = 'none';
                  return;
                }
                data.results.forEach(function(item) {
                  var div = document.createElement('div');
                  div.className = 'autocomplete-item';
                  div.textContent = item.text;
                  div.dataset.value = item.id;
                  div.addEventListener('mousedown', function(e) {
                    e.preventDefault();
                    selectItem(item.id, item.text);
                  });
                  dropdown.appendChild(div);
                });
                dropdown.style.display = 'block';
              });
          }, 250);
        });

        textInput.addEventListener('keydown', function(e) {
          var items = dropdown.querySelectorAll('.autocomplete-item');
          if (!items.length) return;
          if (e.key === 'ArrowDown') {
            e.preventDefault();
            activeIndex = Math.min(activeIndex + 1, items.length - 1);
            updateActive(items);
          } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            activeIndex = Math.max(activeIndex - 1, 0);
            updateActive(items);
          } else if (e.key === 'Enter' && activeIndex >= 0) {
            e.preventDefault();
            var item = items[activeIndex];
            selectItem(item.dataset.value, item.textContent);
          } else if (e.key === 'Escape') {
            dropdown.innerHTML = '';
            dropdown.style.display = 'none';
            activeIndex = -1;
          }
        });

        textInput.addEventListener('blur', function() {
          setTimeout(function() {
            dropdown.innerHTML = '';
            dropdown.style.display = 'none';
          }, 150);
        });

        function selectItem(id, text) {
          hiddenInput.value = id;
          textInput.value = text;
          dropdown.innerHTML = '';
          dropdown.style.display = 'none';
          activeIndex = -1;
        }

        function updateActive(items) {
          items.forEach(function(el, i) {
            el.classList.toggle('active', i === activeIndex);
          });
          if (activeIndex >= 0) {
            items[activeIndex].scrollIntoView({ block: 'nearest' });
          }
        }
      });
    });

    // DOM ready
    document.addEventListener('DOMContentLoaded', function() {
      const readInner = document.querySelector('.read-more-inner');
      const readBtn   = document.querySelector('.read-more button');
      const container = document.querySelector('.read-more-container');
  
      if (readInner && readBtn && container) {
        if (readInner.offsetHeight < 700) {
          readBtn.style.display = 'none';
          container.classList.remove('read-more-container');
        } else {
          readBtn.addEventListener('click', function(evt) {
            evt.preventDefault();
            container.classList.remove('read-more-container');
            readBtn.parentElement.style.display = 'none';
          });
        }
      }

       
    });

    // Bootstrap-like collapse toggle
    document.addEventListener('DOMContentLoaded', function() {
        document.querySelectorAll('[data-toggle="collapse"]').forEach(function(toggle) {
            toggle.addEventListener('click', function(e) {
                e.preventDefault();
                var targetSel = toggle.getAttribute('data-target');
                var target = document.querySelector(targetSel);
                if (!target) return;
                var isOpen = target.classList.contains('show');
                target.classList.toggle('show', !isOpen);
                toggle.setAttribute('aria-expanded', String(!isOpen));
            });
        });
    });

    // Bootstrap-like dropdown toggle
    document.addEventListener('DOMContentLoaded', function() {
        // Grab all dropdown toggles
        var toggles = document.querySelectorAll('[data-toggle="dropdown"]');
      
        // Toggle one dropdown
        toggles.forEach(function(toggle) {
          toggle.addEventListener('click', function(e) {
            e.preventDefault();
            e.stopPropagation();
      
            // Find the .dropdown parent and its menu
            var dropdown = toggle.closest('.dropdown');
            var menu = dropdown.querySelector('.dropdown-menu');
            var isOpen = menu.classList.contains('show');
      
            // Close any open dropdowns first
            closeAll();
      
            if (!isOpen) {
              menu.classList.add('show');
              toggle.setAttribute('aria-expanded', 'true');
            }
          });
        });
      
        // Close on outside click
        document.addEventListener('click', function() {
          closeAll();
        });
      
        // Close on ESC key
        document.addEventListener('keydown', function(e) {
          if (e.key === 'Escape') {
            closeAll();
          }
        });
      
        function closeAll() {
          toggles.forEach(function(toggle) {
            var dropdown = toggle.closest('.dropdown');
            var menu = dropdown.querySelector('.dropdown-menu');
            if (menu.classList.contains('show')) {
              menu.classList.remove('show');
              toggle.setAttribute('aria-expanded', 'false');
            }
          });
        }
      });
      
  })();
  