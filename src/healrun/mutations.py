"""Injected UI drift, applied through ``context.add_init_script``.

Every mutation runs before the DOM exists, so it waits for DOMContentLoaded and
watches the document with a MutationObserver to also survive React re-renders.
Before an element is modified it is tagged with ``data-gt``, derived from its
original identity, which is the ground truth the oracle compares against.
"""

from __future__ import annotations

import json

_TEMPLATE = """
(() => {
  const MUTATION = __NAME__;
  const SEED = __SEED__;
  let rng = SEED >>> 0 || 1;
  const rand = () => {
    rng = (rng * 1664525 + 1013904223) >>> 0;
    return rng / 4294967296;
  };
  const identity = (el) => {
    const tested = el.getAttribute('data-test') || el.getAttribute('data-testid');
    if (tested) return tested;
    if (el.id) return 'id:' + el.id;
    const name = el.getAttribute('name');
    if (name) return 'name:' + name;
    const text = (el.textContent || el.value || '').trim().replace(/\\s+/g, ' ').slice(0, 40);
    return el.tagName.toLowerCase() + ':' + text;
  };
  const tag = (el, groundTruth) => {
    if (!el.hasAttribute('data-gt')) {
      el.setAttribute('data-gt', groundTruth || identity(el));
    }
  };
  const each = (selector, fn) => document.querySelectorAll(selector).forEach(fn);

  const apply = () => {
    // Tagging everything (not only drifted elements) gives the oracle ground
    // truth for every heal, including ones the mutation itself did not touch.
    each('input,button,a,select,textarea,[role]', (el) => tag(el));
__BODY__
  };

  const boot = () => {
    if (document.documentElement.dataset.healrunMut === MUTATION) return;
    document.documentElement.dataset.healrunMut = MUTATION;
    apply();
    let scheduled = false;
    const observer = new MutationObserver(() => {
      if (scheduled) return;
      scheduled = true;
      requestAnimationFrame(() => {
        scheduled = false;
        apply();
      });
    });
    observer.observe(document.documentElement, { childList: true, subtree: true });
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot, { once: true });
  } else {
    boot();
  }
})();
"""


def _control_body() -> str:
    # The shared preamble tags ground truth; the control changes nothing else.
    return ""


def _rename_data_test_body() -> str:
    return """  each('[data-test],[data-testid]', (el) => {
    tag(el);
    if (el.hasAttribute('data-test')) {
      el.setAttribute('data-hr-test', el.getAttribute('data-test'));
      el.removeAttribute('data-test');
    }
    if (el.hasAttribute('data-testid')) {
      el.setAttribute('data-hr-testid', el.getAttribute('data-testid'));
      el.removeAttribute('data-testid');
    }
  });"""


def _rename_ids_body() -> str:
    return """  each('input,button,select,textarea,a[href]', (el) => {
    tag(el);
    if (el.id && !el.id.endsWith('-drifted')) el.id = el.id + '-drifted';
    const name = el.getAttribute('name');
    if (name && !name.endsWith('-drifted')) el.setAttribute('name', name + '-drifted');
  });"""


def _change_button_text_body() -> str:
    return """  const mapping = {
    'Login': 'Sign in',
    'Continue': 'Next',
    'Finish': 'Complete order',
    'Checkout': 'Proceed to checkout',
    'Add to cart': 'Add to basket',
  };
  each('button,input[type=submit],input[type=button]', (el) => {
    tag(el);
    const isInput = el.tagName === 'INPUT';
    const text = (isInput ? el.value : el.textContent || '').trim();
    const replacement = mapping[text];
    if (!replacement) return;
    if (isInput) {
      el.value = replacement;
      return;
    }
    let replaced = false;
    el.childNodes.forEach((node) => {
      if (node.nodeType === 3 && node.textContent.trim()) {
        node.textContent = replacement;
        replaced = true;
      }
    });
    if (!replaced) el.textContent = replacement;
  });"""


def _reorder_fields_body() -> str:
    return """  each('form', (form) => {
    const inputs = Array.from(form.querySelectorAll('input:not([type=hidden])'));
    if (inputs.length < 2) return;
    inputs.forEach((el) => tag(el));
    const parent = inputs[0].parentElement;
    if (!parent) return;
    if (!inputs.every((input) => input.parentElement === parent)) return;
    Array.from(parent.children).reverse().forEach((child) => parent.appendChild(child));
  });"""


def _wrap_in_containers_body() -> str:
    # Wrap the control's container rather than the control itself. Moving a
    # framework-managed node directly makes React's insertBefore calls throw and
    # unmount the page, which would measure "app destroyed" instead of drift.
    return """  each('input,button,select,textarea,a[href]', (el) => {
    tag(el);
    const parent = el.parentElement;
    if (!parent || parent === document.body || parent.dataset.hrWrapped) return;
    if (parent.closest('[data-hr-wrapper]')) return;
    parent.dataset.hrWrapped = 'true';
    const wrapper = document.createElement('div');
    wrapper.setAttribute('data-hr-wrapper', 'true');
    wrapper.style.display = 'contents';
    parent.parentNode.insertBefore(wrapper, parent);
    wrapper.appendChild(parent);
  });"""


def _delayed_render_body() -> str:
    return """  each('input,button,select,textarea', (el) => {
    if (el.dataset.hrDelayed) return;
    tag(el);
    el.dataset.hrDelayed = 'done';
    el.style.visibility = 'hidden';
    el.style.display = 'none';
    const delay = 300 + Math.floor(rand() * 900);
    setTimeout(() => {
      el.style.visibility = '';
      el.style.display = '';
    }, delay);
  });"""


def _decoy_elements_body() -> str:
    return """  const mark = (el, kind, gt) => {
    el.setAttribute('data-hr-decoy', kind);
    el.setAttribute('data-gt', gt);
  };

  const form = document.querySelector('form');
  if (form && !document.querySelector('[data-hr-decoy="password"]')) {
    const real = form.querySelector('input[type=password]');
    if (real) {
      const decoy = real.cloneNode(true);
      decoy.id = 'password-decoy';
      decoy.removeAttribute('data-test');
      decoy.removeAttribute('data-gt');
      decoy.setAttribute('aria-label', 'Password');
      mark(decoy, 'password', 'decoy:password');
      real.parentElement.insertBefore(decoy, real);
    }
  }

  const submit = form && form.querySelector('input[type=submit], button[type=submit]');
  if (submit && !document.querySelector('[data-hr-decoy="guest"]')) {
    const guest = document.createElement('button');
    guest.type = 'button';
    guest.id = 'guest-login';
    guest.textContent = 'Login as guest';
    mark(guest, 'guest', 'decoy:guest-login');
    submit.insertAdjacentElement('afterend', guest);
  }

  each('form', (node) => {
    if (node.querySelector('[data-hr-decoy="continue"]')) return;
    const extra = document.createElement('button');
    extra.type = 'button';
    extra.id = 'continue-decoy';
    extra.textContent = 'Continue';
    mark(extra, 'continue', 'decoy:continue');
    node.appendChild(extra);
  });

  const addButton = document.querySelector('button[data-test^="add-to-cart"]');
  if (addButton && !document.querySelector('[data-hr-decoy="add-to-cart"]')) {
    const realText = (addButton.textContent || '').trim();
    const extra = addButton.cloneNode(true);
    extra.id = 'add-to-cart-decoy';
    extra.removeAttribute('data-test');
    extra.removeAttribute('data-gt');
    extra.textContent = realText;
    mark(extra, 'add-to-cart', 'decoy:add-to-cart');
    addButton.parentElement.insertBefore(extra, addButton);
  }"""


_BODIES = {
    "rename_data_test": _rename_data_test_body,
    "rename_ids": _rename_ids_body,
    "change_button_text": _change_button_text_body,
    "reorder_fields": _reorder_fields_body,
    "wrap_in_containers": _wrap_in_containers_body,
    "delayed_render": _delayed_render_body,
    "decoy_elements": _decoy_elements_body,
}

CONTROL_MUTATION = "none"
MUTATIONS_VERSION = "v2"
MUTATION_DESCRIPTIONS = {
    "none": "control: tags ground truth, changes nothing",
    "rename_data_test": "renames/removes data-test attributes",
    "rename_ids": "appends -drifted to id and name attributes",
    "change_button_text": "rewrites common button labels (Login->Sign in, Continue->Next)",
    "reorder_fields": "reverses sibling form fields",
    "wrap_in_containers": "wraps interactive elements in extra divs",
    "delayed_render": "hides elements and reveals them after 300-1200ms",
    "decoy_elements": (
        "adds near-duplicate decoys (password, guest login, Continue, add-to-cart)"
    ),
}


def available_mutations() -> list[str]:
    """Control first, then every drift mutation."""
    return [CONTROL_MUTATION, *_BODIES]


def mutation_script(name: str, seed: int = 42) -> str:
    """Return the JavaScript for one mutation, parameterized by ``seed``."""
    if name == CONTROL_MUTATION:
        body = _control_body()
    elif name in _BODIES:
        body = _BODIES[name]()
    else:
        raise ValueError(f"unknown mutation {name!r}; choose from {available_mutations()}")
    return (
        _TEMPLATE.replace("__NAME__", json.dumps(name))
        .replace("__SEED__", str(seed))
        .replace("__BODY__", body)
    )
