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
  const markClass = (el, decoyClass) => {
    el.setAttribute('data-hr-decoy-class', decoyClass);
  };
  const testAttributes = ['data-test', 'data-testid', 'data-hr-test', 'data-hr-testid'];
  const ensureTestAttribute = (real, decoy, realValue, decoyValue = null) => {
    const name = testAttributes.find((attribute) => real.hasAttribute(attribute)) || 'data-test';
    if (!real.hasAttribute(name)) real.setAttribute(name, realValue);
    decoy.setAttribute(name, decoyValue || real.getAttribute(name) || realValue);
  };
  const sanitizeVisibleAttributes = (el) => {
    for (const attribute of Array.from(el.attributes)) {
      if (attribute.name === 'data-gt' || attribute.name.startsWith('data-hr-')) continue;
      const value = attribute.value
        .replace(/decoy/gi, 'alternate')
        .replace(/guest/gi, 'member');
      if (value !== attribute.value) el.setAttribute(attribute.name, value);
    }
  };
  const insertBeside = (real, extra) => {
    real.insertAdjacentElement(rand() < 0.5 ? 'beforebegin' : 'afterend', extra);
  };
  const forwardClick = (extra, real) => {
    extra.addEventListener('click', (event) => {
      event.preventDefault();
      event.stopPropagation();
      real.click();
    });
  };
  const hasContinueIdentity = (el) => {
    const values = [
      el.innerText || el.value || '',
      el.id || '',
      el.getAttribute('name') || '',
      ...testAttributes.map((attribute) => el.getAttribute(attribute) || ''),
    ];
    return values.some((value) => /\\b(continue|next)\\b/i.test(value));
  };

  const form = document.querySelector('form');
  if (form && !document.querySelector('[data-hr-decoy="password"]')) {
    const real = form.querySelector('input[type=password]');
    if (real) {
      const decoy = real.cloneNode(true);
      mark(decoy, 'password', 'decoy:password');
      markClass(decoy, 'clone');
      ensureTestAttribute(real, decoy, 'password-field', 'password-field');
      sanitizeVisibleAttributes(decoy);
      insertBeside(real, decoy);
    }
  }

  const submit = form && Array.from(
    form.querySelectorAll('input[type=submit],button[type=submit]')
  ).find((el) => !el.hasAttribute('data-hr-decoy'));
  if (submit && !form.querySelector('[data-hr-decoy="signin"]')) {
    const extra = submit.cloneNode(true);
    mark(extra, 'signin', 'decoy:login-alternative');
    markClass(extra, 'visible_clue');
    extra.id = 'login-alternative';
    if (extra.hasAttribute('name')) extra.setAttribute('name', 'login-option');
    if (extra.tagName === 'INPUT') {
      extra.value = 'Express sign in';
    } else {
      extra.textContent = 'Express sign in';
    }
    ensureTestAttribute(submit, extra, 'login-submit', 'login-express');
    sanitizeVisibleAttributes(extra);
    forwardClick(extra, submit);
    insertBeside(submit, extra);
  }

  each('form', (node) => {
    const real = Array.from(
      node.querySelectorAll('button,input[type=submit],input[type=button]')
    ).find((el) => !el.hasAttribute('data-hr-decoy') && hasContinueIdentity(el));
    if (!real || node.querySelector('[data-hr-decoy="continue"]')) return;
    const extra = real.cloneNode(true);
    mark(extra, 'continue', 'decoy:continue');
    markClass(extra, 'context_clue');
    ensureTestAttribute(real, extra, 'continue-action', 'continue-secondary');
    sanitizeVisibleAttributes(extra);
    const context = document.createElement('section');
    context.setAttribute('aria-label', 'Alternative action');
    context.appendChild(extra);
    forwardClick(extra, real);
    insertBeside(real, context);
  });

  const addButton = document.querySelector(
    'button[data-test^="add-to-cart"],button[data-testid^="add-to-cart"],'
      + 'button[data-hr-test^="add-to-cart"],button[data-hr-testid^="add-to-cart"],'
      + 'input[data-test^="add-to-cart"],input[data-testid^="add-to-cart"],'
      + 'input[data-hr-test^="add-to-cart"],input[data-hr-testid^="add-to-cart"]'
  );
  if (addButton && !document.querySelector('[data-hr-decoy="cart"]')) {
    const extra = addButton.cloneNode(true);
    mark(extra, 'cart', 'decoy:add-to-cart');
    markClass(extra, 'clone');
    ensureTestAttribute(addButton, extra, 'add-to-cart');
    sanitizeVisibleAttributes(extra);
    forwardClick(extra, addButton);
    insertBeside(addButton, extra);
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


def _combined_mutation_names() -> list[str]:
    names = list(_BODIES)
    return [f"{first}+{second}" for first in names for second in names if first != second]


MUTATION_DESCRIPTIONS = {
    "none": "control: tags ground truth, changes nothing",
    "rename_data_test": "renames/removes data-test attributes",
    "rename_ids": "appends -drifted to id and name attributes",
    "change_button_text": "rewrites common button labels (Login->Sign in, Continue->Next)",
    "reorder_fields": "reverses sibling form fields",
    "wrap_in_containers": "wraps interactive elements in extra divs",
    "delayed_render": "hides elements and reveals them after 300-1200ms",
    "decoy_elements": (
        "adds password, alternate sign-in, Continue and add-to-cart alternatives"
    ),
}
MUTATION_DESCRIPTIONS.update(
    {
        name: f"applies {name.split('+')[0]} then {name.split('+')[1]}"
        for name in _combined_mutation_names()
    }
)


def available_mutations() -> list[str]:
    """Control first, then singles and ordered pairs of drift mutations."""
    return [CONTROL_MUTATION, *_BODIES, *_combined_mutation_names()]


def mutation_script(name: str, seed: int = 42) -> str:
    """Return JavaScript for ordered mutations, parameterized by ``seed``."""
    if name == CONTROL_MUTATION:
        body = _control_body()
    else:
        parts = name.split("+")
        if (
            any(part not in _BODIES for part in parts)
            or len(parts) != len(set(parts))
        ):
            raise ValueError(
                f"unknown or repeated mutation {name!r}; "
                f"choose from {available_mutations()}"
            )
        body = "\n".join(_BODIES[part]() for part in parts)
    return (
        _TEMPLATE.replace("__NAME__", json.dumps(name))
        .replace("__SEED__", str(seed))
        .replace("__BODY__", body)
    )
