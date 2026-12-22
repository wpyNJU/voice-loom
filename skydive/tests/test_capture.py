from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
import computer_use as cu
import cu_duplex as engine


CROP = (150, 280, 730, 850)


class GameCapture(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.rec = {}
        self.capture = cu.ModeScreenStream(True, 2, CROP, (1470, 956), self.rec)
        self.native = self.enterContext(patch.object(cu, "FastScreenStream"))
        self.stream = self.native.return_value
        self.stream.start = AsyncMock(return_value=True)
        self.stream.close = AsyncMock()
        self.local = self.enterContext(patch.object(cu, "capture_screen_local",
            AsyncMock(return_value=("YQ==", "image/jpeg"))))

    async def test_timeout_recovery(self):
        self.stream.read_error = "timeout"
        self.stream.read_event = AsyncMock(side_effect=[None, dict(type="frame", data="eA==", w=480)])
        first = await self.capture.read_event()
        self.native.assert_called_once_with(fps=8, width=480, quality=.52, crop=CROP, diff_thresh=0)
        self.local.assert_awaited_once_with(480, region=(220,268,853,545))
        second = await self.capture.read_event()
        self.assertEqual((first["crop"], second["crop"]), (CROP, CROP))
        self.assertEqual([v["source"] for v in self.rec["capture_log"]], ["screencapture","sck"])
        self.stream.close.assert_not_awaited()

    async def test_reopen_after_failure(self):
        self.stream.start.side_effect = [False, True]
        self.stream.read_event = AsyncMock(return_value=dict(type="frame", data="eA==", w=480))
        self.assertEqual((await self.capture.read_event())["source"], "screencapture")
        self.capture.retry_at = 0
        self.assertEqual((await self.capture.read_event())["source"], "sck")

    async def test_wrong_size_cannot_be_sent_as_crop(self):
        self.stream.read_event = AsyncMock(return_value=dict(type="frame", data="full", w=960))
        self.local.return_value = ("", "image/jpeg")
        self.assertEqual((await self.capture.read_event())["type"], "unavailable")
        self.stream.close.assert_awaited_once()

    def test_mapping(self):
        action = dict(x=500, y=500, x2=1000, y2=1000)
        engine._map_crop(action, None)
        self.assertEqual(action["x"],500)
        engine._map_crop(action, CROP)
        self.assertEqual(action, dict(x=440,y=565,x2=730,y2=850))

    async def test_ocr_local_ax_global(self):
        runner = engine.FullDuplexRunner({"computer_use_enabled": True}, {})
        action = dict(action="click",target="Start",x=440,y=565)
        with patch.object(cu,"execute_action",AsyncMock(return_value={"ok":True})), \
             patch.object(cu,"find_ax_target",AsyncMock(side_effect=[{},dict(found=True,x=500,y=500)])), \
             patch.object(cu,"find_ocr_target",AsyncMock(return_value=dict(found=True,x=500,y=500))):
            for expected in [(440,565),(500,500)]:
                _,_,args = await runner._execute_local_action(action,"image",AsyncMock(),CROP)
                self.assertEqual((args["x"],args["y"]),expected)
