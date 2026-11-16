import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from PIL import Image
import bot
from naver_publisher_aside import PublishNeedsReview

class SlackPipelineTests(unittest.TestCase):
    def run_pipeline(self, failure=None):
        data={'model_key':'PCX125','year':'2026','color':'테스트',
              'region':'테스트 지역','installer':'테스트','options':'테스트 옵션',
              'extra_options':'','special_message':'','acquisition_type':'인수형'}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(bot.settings,'output_dir',tmp), \
             patch.object(bot,'download_images') as download, \
             patch.object(bot,'PublishLogger'), \
             patch.object(bot,'ProgressTracker') as progress, \
             patch.object(bot,'NaverBlogPublisher') as publisher:
            images=[]
            for i in range(4):
                path=Path(tmp)/('source%d.jpg'%i)
                Image.new('RGB',(1600,1000),(240,i*20,220)).save(path)
                images.append(path)
            download.return_value=images
            publisher.return_value.publish.return_value='https://blog.naver.com/ridyservice/123456'
            publisher.return_value.publish.side_effect=failure
            bot.process_publish(MagicMock(), {'channel':'test-channel','ts':'123.456'}, data,
                                'test-user',[{}]*4)
            self.assertEqual(publisher.return_value.publish.call_count,1)
            args=publisher.return_value.publish.call_args.kwargs
            self.assertEqual(args['job_key'],'test-channel:123.456')
            self.assertEqual(len(args['images']),6) # 4 optimized/watermarked + 2 emojis
            self.assertEqual(len(args['footer_images']),2)
            self.assertTrue(all(Path(p).is_file() for p in args['images']))
            if failure:
                progress.return_value.error.assert_called_once()
                progress.return_value.finish.assert_not_called()
            else:
                progress.return_value.finish.assert_called_once()

    def test_slack_processing_reaches_aside(self): self.run_pipeline()
    def test_uncertain_publish_never_retries(self): self.run_pipeline(PublishNeedsReview('PUBLISH_UNCERTAIN'))

if __name__=='__main__': unittest.main()
