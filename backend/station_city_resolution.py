"""Resolve report cities from a task directory snapshot and retained manual mappings."""
import copy


def read_directory(expected_version=None):
    import lanorange_mdr_directory as mdr_dir
    result = mdr_dir.load(expected_version=expected_version)
    return copy.deepcopy(result)


def resolver(directory, overrides):
    candidates = {}
    for station in directory.get('stations', []):
        candidates.setdefault(station['name'].strip(), set()).add(station['city'])
    issues = {}

    def resolve(team):
        team = str(team or '').strip()
        manual = overrides.get(team, '')
        cities = candidates.get(team, set())
        if manual:
            if cities and cities != {manual}:
                issues[team] = (team, manual, '、'.join(sorted(cities)), '保留人工配置；后台归属不同，请核对')
            return manual
        if len(cities) == 1:
            return next(iter(cities))
        issues[team] = (team, '', '、'.join(sorted(cities)), '同名站点跨城市，待核对' if cities else '目录未匹配，待核对')
        return ''

    return resolve, issues
