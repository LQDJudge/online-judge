from types import SimpleNamespace
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase

from judge.auto_review.signature import SIGNATURE_RUNTIMES, relevant_signature_config
from judge.models import ProblemSignatureGrader
from judge.utils.problem_data import ProblemDataCompiler
from judge.views.problem_data import ProblemSignatureGraderForm


class Collection:
    def __init__(self, values):
        self.values = values

    def all(self):
        return self.values


class CommunicationProblemDataCompilerTest(SimpleTestCase):
    def setUp(self):
        self.problem = SimpleNamespace(
            signature_graders=Collection(
                [
                    SimpleNamespace(
                        language="c",
                        handler=SimpleNamespace(name="problem/stub.cpp"),
                        header=SimpleNamespace(name="problem/task.h"),
                    ),
                    SimpleNamespace(
                        language="java",
                        handler=SimpleNamespace(name="problem/grader.java"),
                    ),
                ]
            )
        )
        self.data = SimpleNamespace(
            generator=None,
            zipfile=None,
            output_limit=None,
            output_prefix=None,
            checker="testlibcms",
            checker_args="{}",
            custom_checker_cpp=None,
            interactive_judge=None,
            fileio_input="",
            fileio_output="",
            output_only=False,
            binary_data=False,
            output_zip_size_mb=None,
            testcase_validator=None,
            communication_manager=SimpleNamespace(name="problem/manager.cpp"),
            communication_num_processes=1,
            use_ioi_signature=True,
        )

        self.enterContext(
            patch("judge.utils.problem_data._get_latest_cpp_key", return_value="CPP20")
        )

    def compile(self):
        return ProblemDataCompiler(self.problem, self.data, [], []).make_init()

    def test_emits_cpp_and_java_signature_handlers(self):
        init = self.compile()

        self.assertEqual(
            init["communication"]["signature"],
            {
                "entry": "stub.cpp",
                "header": "task.h",
                "java": {"entry": "grader.java"},
            },
        )

    def test_non_cpp_graders_do_not_require_a_cpp_stub_or_header(self):
        graders = [
            SimpleNamespace(
                language=key,
                handler=SimpleNamespace(name="problem/grader." + extensions[0]),
            )
            for key, (_, extensions) in ProblemSignatureGrader.HANDLERS.items()
            if key != "c"
        ]
        self.problem.signature_graders = Collection(graders)
        config = self.compile()
        self.assertEqual(config["communication"]["manager"]["lang"], "CPP20")
        self.assertNotIn("signature_grader", config)
        signature = config["communication"]["signature"]
        self.assertEqual(
            signature,
            {g.language: {"entry": g.handler.name.split("/")[1]} for g in graders},
        )
        self.data.communication_manager = None
        self.data.communication_num_processes = None
        self.data.checker = "standard"
        self.assertEqual(self.compile()["signature_grader"], signature)

    def test_each_handler_upload_and_review_projection(self):
        self.assertEqual(set(SIGNATURE_RUNTIMES), set(ProblemSignatureGrader.HANDLERS))
        for language, (_, extensions) in ProblemSignatureGrader.HANDLERS.items():
            for extension in extensions:
                with self.subTest(language=language, extension=extension):
                    form = ProblemSignatureGraderForm(
                        data={"language": language},
                        files={
                            "handler": SimpleUploadedFile(
                                "grader." + extension, b"source"
                            )
                        },
                    )
                    self.assertTrue(form.is_valid(), form.errors)
            if language == "c":
                continue
            config = {key: {"entry": key} for key in SIGNATURE_RUNTIMES if key != "c"}
            config.update(entry="grader.cpp", header="task.h")
            for runtime in SIGNATURE_RUNTIMES[language]:
                with self.subTest(runtime=runtime):
                    projected = relevant_signature_config(
                        {"communication": {"signature": config}}, [runtime]
                    )
                    self.assertEqual(
                        projected["communication"]["signature"],
                        {language: config[language]},
                    )

    def test_wrong_language_handler(self):
        form = ProblemSignatureGraderForm(
            data={"language": "pascal"},
            files={"handler": SimpleUploadedFile("grader.rs", b"source")},
        )
        self.assertFalse(form.is_valid())
        self.assertIn(".pas", str(form.errors["handler"]))
