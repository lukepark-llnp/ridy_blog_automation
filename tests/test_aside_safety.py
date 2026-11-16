import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from naver_publisher_aside import NaverBlogPublisherAside, PublishNeedsReview, valid_post_url

class PublisherSafetyTests(unittest.TestCase):
    def test_url_must_be_exact_blog_and_post(self):
        self.assertTrue(valid_post_url('https://blog.naver.com/ridyservice/123456', 'ridyservice'))
        for url in ['https://blog.naver.com/ridyservice?Redirect=Write',
                    'https://blog.naver.com/ridyservice',
                    'https://blog.naver.com/other/123',
                    'https://blog.naver.com.evil.example/ridyservice/123',
                    'https://nid.naver.com/nidlogin.login']:
            self.assertFalse(valid_post_url(url, 'ridyservice'))

    def test_uncertain_commit_is_not_republished(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch('naver_publisher_aside.STATE_DIR', Path(tmp)), patch('naver_publisher_aside.AsideMCP') as mcp:
                import hashlib
                key = hashlib.sha256(b'slack-event').hexdigest()
                job = Path(tmp)/key
                job.mkdir()
                (job/'state.json').write_text(json.dumps({'commit_started':True,'status':'needs_review'}))
                with self.assertRaises(PublishNeedsReview):
                    NaverBlogPublisherAside().publish('title','',[],data=[{'type':'text','content':'body'}],job_key='slack-event')
                mcp.assert_not_called()

    def test_completed_delivery_returns_existing_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch('naver_publisher_aside.STATE_DIR', Path(tmp)), patch('naver_publisher_aside.AsideMCP') as mcp:
                import hashlib
                job = Path(tmp)/hashlib.sha256(b'completed').hexdigest()
                job.mkdir()
                url='https://blog.naver.com/ridyservice/123456'
                (job/'state.json').write_text(json.dumps({'status':'published','url':url,'commit_started':True}))
                result=NaverBlogPublisherAside().publish('title','',[],data=[{'type':'text','content':'body'}],job_key='completed')
                self.assertEqual(result,url)
                mcp.assert_not_called()

    def test_missing_image_fails_before_browser(self):
        with patch('naver_publisher_aside.AsideMCP') as mcp:
            with self.assertRaises(ValueError):
                NaverBlogPublisherAside().publish('title','',['/nonexistent/file.jpg'],data=[{'type':'image_group','indices':[0]}])
            mcp.assert_not_called()

if __name__=='__main__': unittest.main()
