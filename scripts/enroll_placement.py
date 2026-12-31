"""Say whether a project belongs in the factory it is about to join.

Advice only. Whoever runs a factory can see everything in it, so a person decides who that may be.
"""
from enroll_github import people
from factory_common import Invalid

READS = 12


def owners(sources):
    return {s["repo"].split("/")[0] for s in sources}


def viewers(sources, seen):
    """IDs of the people who can open these private repositories. None when that cannot be established."""
    if not sources or any(not s or s.get("private") is not True for s in sources):
        return None
    found = set()
    for repo in (s["repo"] for s in sources):
        if repo not in seen:
            try:
                seen[repo] = people(repo) if len(seen) < READS else None
            except Invalid:
                seen[repo] = None
        if seen[repo] is None:
            return None
        found |= seen[repo]
    return found


def count(n):
    return "1 person" if n == 1 else f"{n} people"


def answer(project, here, suggestion, why, action):
    return dict(suggestion=suggestion, question=f"May everyone who runs this factory see everything in {project}?",
                why=why, already_here=sorted(here), next=action)


def ask(project, here, why):
    return answer(project, here, "ask", why, f"Ask the person responsible for {project}. "
                                             "If the answer is no, set up a separate factory for it.")


def advise(project, repos, others):
    """Compare a project with those already here: `others` maps each one to its GitHub sources, None for a local one."""
    mine = [s if "url" in s else None for s in repos.values()]
    if not others:
        return answer(project, others, "here", ["It is the first project in this factory."],
                      "Approve if the answer is yes. Ask again before adding another project.")
    known = [s for s in mine if s]
    here = [s for rows in others.values() for s in rows if s]
    if known and here and not {o.lower() for o in owners(known)} & {o.lower() for o in owners(here)}:
        return answer(project, others, "own_factory",
                      [f"{project} belongs to {', '.join(sorted(owners(known)))} on GitHub. "
                       f"The projects already here belong to {', '.join(sorted(owners(here)))}."],
                      "Set up a separate factory, unless the person responsible confirms that the answer is yes.")
    seen, unknown = {}, []
    team = viewers(mine, seen)
    groups = {}
    for name, rows in sorted(others.items()):
        group = viewers(rows, seen) if team is not None else None
        if group is None:
            unknown.append(name)
        else:
            groups[name] = group
    why = []
    if groups:
        outside = len(set.union(*groups.values()) - team)
        inside = len(team - set.intersection(*groups.values()))
        if outside:
            why.append(f"{count(outside)} who can open a project already here cannot open {project}.")
        if inside:
            why.append(f"{count(inside)} who can open {project} cannot open every project already here.")
    if unknown:
        why.append(f"Could not compare who can open {project} with: {', '.join(unknown)}.")
    if why:
        return ask(project, others, why)
    return answer(project, others, "here", ["The same people can open this project and every project already here."],
                  "Approve if the answer is yes.")
