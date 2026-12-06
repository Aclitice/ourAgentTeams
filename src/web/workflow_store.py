"""Local immutable template revisions. Editing never mutates an active run."""
from src import config
from src.web.state import atomic, read, identifier
from src.leader.workflows import validate_definition
from src.memory.evidence import Evidence, fingerprint
from src.evals.runner import lock
import uuid


def root():
    return config.DATA_DIR / 'workflows'


def get(template, version):
    template = identifier(template)
    if type(version) is not int or version < 1:
        raise ValueError('无效模板版本')
    row = read(root()/template/f'{version}.json')
    if not row:
        raise ValueError('模板版本不存在')
    if row['digest'] != fingerprint(row['definition']):
        raise ValueError('模板内容与版本凭据不一致')
    return row


def save(definition, template=None, base_version=None):
    definition = validate_definition(definition, config.load_config())
    template = identifier(template) if template else 'wf_' + uuid.uuid4().hex[:12]
    with lock(Evidence(), 'workflow-templates'):
        directory = root()/template
        versions = sorted(int(p.stem) for p in directory.glob('*.json') if p.stem.isdigit())
        latest = versions[-1] if versions else 0
        if latest != (base_version or 0):
            raise ValueError('模板已有新版本，请重新打开后保存，避免覆盖其他编辑')
        version = latest + 1
        row = {'id': template, 'version': version, 'definition': definition, 'digest': fingerprint(definition)}
        atomic(directory/f'{version}.json', row)
        return row


def listing():
    result = []
    for directory in sorted(root().glob('*')):
        versions = sorted((int(p.stem) for p in directory.glob('*.json') if p.stem.isdigit()), reverse=True)
        if versions:
            row = get(directory.name, versions[0])
            result.append({'id': row['id'], 'version': row['version'], 'name': row['definition']['name'],
                           'versions': versions})
    return result
