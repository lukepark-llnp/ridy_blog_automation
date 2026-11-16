"""Explicit live smoke test. Publishes a marked test and deletes that exact post."""
import argparse
import base64
import json
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from aside_mcp import AsideMCP
from config import settings
from footer_manager import get_footer_images
from naver_publisher_aside import NaverBlogPublisherAside, valid_post_url
from structure_generator import structure_gen


def cleanup(url, title, folder):
    if not valid_post_url(url, settings.naver_id) or not title.startswith('[자동화 테스트]'):
        raise ValueError('Refusing cleanup of an unmarked/non-test URL')
    with AsideMCP(settings.aside_executable, settings.aside_profile, settings.aside_host) as client:
        pub = NaverBlogPublisherAside()
        pub.client = client
        pub.job_dir = folder
        client.repl('var bp = await openTab(' + json.dumps(url) + '); var fr=bp.frameLocator("#mainFrame");')
        tree = pub._snapshot('before-test-delete')
        if title not in tree or pub._json('bp.url()') != url:
            raise RuntimeError('Test title/URL mismatch; refusing deletion')
        result = client.call('repl', {'code':'display(await bp.screenshot({fullPage:true}))', 'title':'Test post evidence'})
        for part in result.get('content', []):
            if part.get('type') == 'image':
                (folder/'published.png').write_bytes(base64.b64decode(part['data']))
        client.repl('await fr.getByRole("link",{name:"삭제",exact:true}).click();')
        pub._snapshot('after-test-delete')
        # A deleted post redirects the owner to the blog home. Aside may report
        # readiness timeout on Naver's alert/redirect; inspect actual state next.
        try:
            client.repl('await bp.goto(' + json.dumps(url) + ');')
        except RuntimeError as exc:
            if 'NavigationReadinessTimeoutError' not in str(exc):
                raise
        tree = pub._snapshot('deleted-url-check')
        actual = pub._json('bp.url()')
        deleted = actual.rstrip('/') == settings.naver_blog_url.rstrip('/') and title not in tree
        (folder/'cleanup.json').write_text(json.dumps({'url':url,'title':title,'deleted':deleted,'redirect':actual},ensure_ascii=False,indent=2))
        client.repl('await closeTab(bp)')
        if not deleted:
            raise RuntimeError('Deletion has not been confirmed: ' + url)
        return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--publish-test', action='store_true', required=True)
    ap.add_argument('--fixture', type=Path, required=True)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    stamp=time.strftime('%Y%m%d-%H%M%S')
    folder=ROOT/'output'/'aside_migration'/stamp
    folder.mkdir(parents=True)
    fixture=json.loads(args.fixture.read_text())
    data={**fixture['input_data'], 'special_message':''}
    optimized=fixture['steps']['optimize']['details']['optimized_paths']
    post_dir=Path(optimized[0]).parent.parent
    images=sorted((post_dir/'watermarked').glob('*.jpg'))
    elements=structure_gen.generate_elements(data,image_count=len(images))
    title='[자동화 테스트] Aside 발행 점검 '+stamp
    elements[0]['content']='자동 발행 기능 점검용입니다. 실제 신규 출고 안내가 아닙니다. 확인 후 삭제합니다.'
    pub=NaverBlogPublisherAside()
    url=None
    failure=None
    try:
        url=pub.publish(title,'',images+[ROOT/'assets/emoji_45.png', ROOT/'assets/emoji_46.png'],
                        get_footer_images(),elements,['자동화테스트'],job_key='smoke-'+stamp,
                        visibility='전체공개')
        print('VERIFIED',url,flush=True)
    except Exception as exc:
        failure=exc
        url=pub.state.get('url')
    finally:
        (folder/'result.json').write_text(json.dumps({'url':url,'error':str(failure) if failure else None,'job_dir':str(pub.job_dir)},ensure_ascii=False,indent=2))
        if url:
            cleanup(url,title,folder)
            print('DELETED',url,flush=True)
    if failure:
        raise failure
    print('PASS',folder,flush=True)

if __name__=='__main__':
    main()
