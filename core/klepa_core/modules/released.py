"""Every version of the modules that came with a released Klepa: the hash of its files, and the version (#882). By these
Core knows an installed module as her own, whatever its name says, and offers the owner the version that comes with her
now.

Who changes a module in `shipped/` adds its new hash here (tests/test_module_updates.py asks for it); the hash of a
released version stays. Each version named here has its sentence in the module's [changes] (#1226)."""

RELEASED: dict[str, dict[str, str]] = {
    "mail": {
        "4a90efb406b0d54c505ed19742f769f757481a3c06edc68dba124fdb0f6404de": "0.1.0",
        "54f269157d1d8e92f109b7ef1f32b6179af89d2a9cbc2233a23792f556687477": "0.2.0",
        "e5972595d8a716d1de2b8b0f9546e4efafac9b1dd62a24d5fa58463936c90ca8": "0.3.0",
        "7d7854a2b0f0ea4c6557130d44cbaf7382b93b042c54fe4b27c1e58828f69e06": "0.4.0",
        "cc9b9d6c7b429529a3ffd99fb3438ded0779ef9189e89f1add4e01b06542c6c7": "0.4.1",
        "7daac94f0af61a3658a6c016e0ae4c9cf2ea2d6db723c1900f336a3c43253ee0": "0.4.2",
        "0444a3e5ebb3a0a604e5657fcea2cb4b43b8b845ebbb9f3bc375de9a2eb1f25e": "0.4.3",
        "590a6d803ae7b0853e5976e21045f7539f3d8db388d60333881793e1d3966981": "0.5.0",
    },
    "weather": {
        "39e76860d6a4fb63eb07abe8e99e3735caae58a910232ef5a026bde23c8f3140": "0.1.0",
        "1495ebfbb387fa405d86b375c3fc1ebaede6a54c92828fd7a0b593aa94586976": "0.1.1",
        "cdab81b369efcfd2a3bc3b4f435056e4b29b3620b9e2afe747ee31de15787298": "0.1.2",
    },
}
