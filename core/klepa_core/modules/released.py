"""Every version of the modules that came with a released Klepa, by the hash of its files (#882). By these Core knows an
installed module as her own, whatever its name says, and offers the owner the version that comes with her now.

Who changes a module in `shipped/` adds its new hash here (tests/test_module_updates.py asks for it); the hash of a
released version stays."""

RELEASED: dict[str, set[str]] = {
    "mail": {
        "4a90efb406b0d54c505ed19742f769f757481a3c06edc68dba124fdb0f6404de",  # 0.1.0
        "54f269157d1d8e92f109b7ef1f32b6179af89d2a9cbc2233a23792f556687477",  # 0.2.0
        "e5972595d8a716d1de2b8b0f9546e4efafac9b1dd62a24d5fa58463936c90ca8",  # 0.3.0
        "7d7854a2b0f0ea4c6557130d44cbaf7382b93b042c54fe4b27c1e58828f69e06",  # 0.4.0
        "cc9b9d6c7b429529a3ffd99fb3438ded0779ef9189e89f1add4e01b06542c6c7",  # 0.4.1
        "7daac94f0af61a3658a6c016e0ae4c9cf2ea2d6db723c1900f336a3c43253ee0",  # 0.4.2
    },
    "weather": {
        "39e76860d6a4fb63eb07abe8e99e3735caae58a910232ef5a026bde23c8f3140",  # 0.1.0
        "1495ebfbb387fa405d86b375c3fc1ebaede6a54c92828fd7a0b593aa94586976",  # 0.1.1
    },
}
