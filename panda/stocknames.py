"""The stock names, copied from `docs/stock-names.md`, in that file's numbered order.

A name is only ever replaced in place, never renumbered. When a list runs out it starts
again from the same names.
"""

from __future__ import annotations

STABLE: tuple[str, ...] = ("Cane-a-Cola", "McBamboo's", "Panda & Panda")
"""The three stable stocks."""

TECH: tuple[str, ...] = (
    "Bamazon", "NapFlix", "Ubear", "Bearbnb", "PawPal", "Teslaw", "PandaSoft", "Envydia",
    "MetaWorse", "Pawple", "OpenPaw", "Adobear", "Snooze", "Gnawgle", "Pawtify", "Cubtel",
    "Advanced Micro Dens", "Pandsung", "Roaracle", "Snailsforce", "International Bamboo Machines",
    "Cubsco", "Dellirious", "Hungry Panda", "Snory", "Nintendoze", "Readn't", "Discub", "Twitchy",
    "ChewTube", "TikNap", "Snackchat", "Pawterest", "LinkedOut", "Ex-Twitter", "WhatsNap",
    "Tell-a-Grandma", "Slacking", "Dropbear", "Chompify", "eBear", "Eatsy", "Lyft Behind",
    "DoorCrash", "Instacub", "Black & White Stripe", "Squabble", "Robbinhood", "Coinbasic",
    "Pandantir", "Snowpaw", "Cloudbear", "CrowdStruck", "Atlazian", "GitCub", "Snack Overflow",
    "Pandva", "Figment", "Commotion", "Duolingrowl", "Snoreku", "GoSlow", "Sitbit", "Grrrmin",
    "Pelonap", "Riviyawn", "Lucid Dreaming", "WayNo", "SpacePaws", "Blue Bearigin",
    "Bearston Dynamics", "Qualcalm", "Bearcom", "Microwave", "ASMR", "Arm & Leg", "Laggytech",
    "Grazer", "Corsnore", "Half Valve", "Steamed Bamboo", "Electronic Farts", "Ubisloth",
    "Inactivision", "Drizzle", "Quiet Games", "Epic Naps", "Robloaf", "Disunity", "Pandthropic",
    "Perplexed", "Midgourmet", "Bear Hugging Face", "Tinbear", "Bumblebear", "Unhinged",
    "Yelp Me", "Expandia", "Booking.nom", "Nopekia",
)
"""Tech, numbers 1 to 100."""

MEME: tuple[str, ...] = (
    "GameStomp", "Bed Bath & Bamboo", "Bored Panda Yacht Club", "BlackBeary", "FTPaws", "Kodiak",
    "Theranope", "WeNap", "Pandacoin", "Fur Festival", "Enwrong", "Blockbearster",
    "Beanie Bearbies", "Quibear", "AMZzz Theatres", "Lehman Bearthers", "Silicon Valley Bonk",
    "Toys Were Us", "Tears", "RadioShook", "MyEmptySpace", "Juice Zero", "Segwhy", "Broken Glass",
    "Zzzune", "Pits.com", "Nevergrande", "Low Spirit Airlines", "Tupperwhere", "Crooks",
    "Krispy Scheme", "Rolling Downhill Motors", "Pawnzi Partners", "Made Off With It", "Lunacy",
    "UnsafeMoon", "Shiba Pawnu", "Tulip Season", "Vine Boom", "Ozempanda", "Trust Me Bro Capital",
    "Definitely Not A Scam", "Totally Not A Pyramid", "Not Financial Advice", "Rug Pull Rugs",
    "Right Click Save", "Fidget Spinner Futures", "Stonkasaurus", "Moonbear", "Bonkers",
    "Rent Money", "Uncle's Crypto Tip", "Divorce Fund", "Left On Read", "One More Game",
    "Lag Industries", "Skill Issue Inc", "Touch Grass Farms", "My Ex's Startup",
    "Down Bad Holdings", "Buy High Sell Low", "Diamond Paws", "Paper Paws", "To The Moon Travel",
    "Dip Buyers Anonymous", "Bagholders United", "Margin Call Center", "YOLO Corp", "FOMO Foods",
    "Copium Labs", "Hopium Energy", "Cope & Seethe LLP", "Bamboozled Inc", "Loan Shark Tank",
    "Mom's Credit Card", "College Fund", "Student Loans", "Dad's Retirement", "Free Money Glitch",
    "Infinite Money LLC", "This Is Fine Insurance", "Big Brain Trading", "Smooth Brain Capital",
    "Sus Ventures", "Speak To The Manager", "Crypto Bro University", "Alpha Male Podcast",
    "Sigma Grindset", "Dropshipwreck", "Flat Earth Cruises", "Fell Off A Truck",
    "Garage Rocket Club", "Magic Beans Co", "Snake Oil Energy", "Titanic Repairs",
    "Gas Station Sushi", "Raccoon Daycare", "Florida Man Holdings", "Five Star Dumpster",
    "Last Braincell",
)
"""Meme, numbers 101 to 200."""

MYSTERY: tuple[str, ...] = (
    "Project Eggplant", "Unmarked Van LLC", "The Basement", "Untitled Company",
    "Company Name Here", "Nothing To See Here", "The Other Warehouse", "Suspicious Crate",
    "Room 404", "Classified", "Redacted Holdings", "Trench Coat Partners", "Three Raccoons Inc",
    "Locked Door", "Do Not Open", "Mystery Meat", "Lost Luggage", "The Briefcase",
    "Offshore Something", "Shell Company", "Who's Asking", "No Comment", "Ask Again Later",
    "Fake Mustache Group", "Back Alley Goods", "Area 52", "The Thing", "Wrong Number",
    "Unknown Caller", "Page Not Found", "Unlabeled Jar", "Strange Noise", "The Neighbor's Shed",
    "Third Drawer Down", "Blank Check", "Secret Ingredient", "Odd Sock", "Plan B", "Plan C",
    "Placeholder", "Test Company Please Ignore", "Miscellaneous", "The Usual Place",
    "A Guy I Know", "Foggy Window", "Hidden Fees", "Secret Menu", "The Fine Print", "Loading",
    "To Be Announced",
)
"""Mystery, numbers 201 to 250. Vague on purpose."""

OPENING: tuple[tuple[str, str], ...] = (
    *(("stable", name) for name in STABLE),
    *(("tech", name) for name in TECH[:9]),
    *(("meme", name) for name in MEME[:5]),
    *(("mystery", name) for name in MYSTERY[:3]),
)
"""(list, name) of the 20 stocks the market opens with, in slot order."""
