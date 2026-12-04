#!/usr/bin/env python3
#
# Copyright (c) 2024-2025 ABXR Labs, Inc.
# Released under the MIT License. See LICENSE file for details.
#

"""Checks for values in an automations file, shared by the file loader, triggers and tasks.

Each takes the value and `where`, a description of its place in the file, and returns the cleaned value or raises
ValueError naming the place and the problem.
"""


def mapping(value, where, required=(), optional=()):
    if not isinstance(value, dict):
        raise ValueError(f"{where}: expected a mapping")
    problems = []
    missing = [key for key in required if key not in value]
    if missing:
        problems.append(f"missing {', '.join(missing)}")
    unknown = sorted(map(str, set(value) - set(required) - set(optional)))
    if unknown:
        problems.append(f"unknown key(s) {', '.join(unknown)}")
    if problems:
        raise ValueError(f"{where}: {'; '.join(problems)}")
    return value


def text(value, where):
    if isinstance(value, bool):
        raise ValueError(f"{where}: expected text, got {str(value).lower()} "
                         f"(YAML reads unquoted yes, no, on and off as true or false; put the text in quotes)")
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: expected a non-empty string")
    return value.strip()


def boolean(value, where):
    if not isinstance(value, bool):
        raise ValueError(f"{where}: expected true or false")
    return value


def whole_number(value, where, minimum=None, maximum=None):
    if (isinstance(value, bool) or not isinstance(value, int)
            or (minimum is not None and value < minimum) or (maximum is not None and value > maximum)):
        if minimum is not None and maximum is not None:
            limits = f" from {minimum} to {maximum}"
        elif minimum is not None:
            limits = f", at least {minimum}"
        elif maximum is not None:
            limits = f", at most {maximum}"
        else:
            limits = ""
        raise ValueError(f"{where}: expected a whole number{limits}")
    return value


def ids(value, where):
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError(f"{where}: expected a non-empty list of IDs")
    return frozenset(v.strip() for v in value)


def all_of(value, registry, where, kind):
    """Every registered kind (trigger) a `when:` mapping names, at least one, each built with the options it
    accepts. Returns the configured instances in the order the file gives them."""
    if not isinstance(value, dict):
        raise ValueError(f"{where}: expected a mapping")
    named = [key for key in value if key in registry]
    if not named:
        unknown = ', '.join(sorted(map(str, value))) or 'nothing'
        raise ValueError(f"{where}: expected at least one {kind} out of {', '.join(sorted(registry))}; "
                         f"found {unknown}")

    accepted = {option for key in named for option in registry[key].options}
    unknown = sorted(map(str, set(value) - set(named) - accepted))
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {', '.join(unknown)}")

    return [registry[key].from_config(value[key], {k: v for k, v in value.items() if k in registry[key].options},
                                      where)
            for key in named]


def one_of(value, registry, where, kind):
    """Pick the single registered kind (trigger or task) a `when:` or `then:` mapping names.

    The mapping holds exactly one registered key, whose value configures it, plus any options that kind accepts.
    Returns the configured instance. `from_config` gets `where` for the mapping itself, so the value's place is
    f"{where}: {cls.key}" and an option's is f"{where}: {option}".
    """
    if not isinstance(value, dict):
        raise ValueError(f"{where}: expected a mapping")
    known = ', '.join(sorted(registry))
    named = [key for key in value if key in registry]

    if not named:
        unknown = ', '.join(sorted(map(str, value))) or 'nothing'
        raise ValueError(f"{where}: expected one {kind} out of {known}; found {unknown}")
    if len(named) > 1:
        raise ValueError(f"{where}: found {' and '.join(sorted(named))}; give one {kind} per entry, as a list to do "
                         f"several")

    key = named[0]
    cls = registry[key]
    options = {k: v for k, v in value.items() if k != key}
    unknown = sorted(map(str, set(options) - set(cls.options)))
    if unknown:
        accepted = f"; {key} accepts {', '.join(cls.options)}" if cls.options else ""
        raise ValueError(f"{where}: unknown key(s) {', '.join(unknown)}{accepted}")

    return cls.from_config(value[key], options, where)
